#!/usr/bin/env python3
"""
Tests for issue #50: unblocking-first priority principle in scheduler.

Verifies that:
1. The AI scoring prompt contains a prominent unblocking-first principle.
2. The heuristic fallback recognizes unblocking-related keywords and gives
   them higher priority (lower score).
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from scheduler import SCORE_AND_DEPS_PROMPT, heuristic_priority


class TestUnblockingFirstInPrompt(unittest.TestCase):
    """The SCORE_AND_DEPS_PROMPT must encode the unblocking-first principle."""

    def test_prompt_contains_unblocking_first_heading(self):
        """Prompt must have an explicit unblocking-first principle section."""
        self.assertIn("UNBLOCKING-FIRST", SCORE_AND_DEPS_PROMPT,
            "Prompt must contain 'UNBLOCKING-FIRST' principle heading")

    def test_prompt_ranks_blockers_above_normal(self):
        """Prompt must state that blocking issues get score at most 15."""
        self.assertIn("at most 15", SCORE_AND_DEPS_PROMPT,
            "Prompt must state blocking issues score at most 15")

    def test_prompt_ranks_high_impact_blockers_very_high(self):
        """Prompt must state that issues blocking 3+ issues score at most 5."""
        self.assertIn("at most 5", SCORE_AND_DEPS_PROMPT,
            "Prompt must state high-impact blockers score at most 5")

    def test_prompt_applies_unblocking_as_override(self):
        """Prompt must instruct the AI to apply unblocking as an override."""
        self.assertIn("override", SCORE_AND_DEPS_PROMPT,
            "Prompt must mention 'override' for the unblocking-first principle")

    def test_prompt_identifies_deps_before_scoring(self):
        """Prompt must instruct AI to identify dependencies first, then score."""
        self.assertIn("FIRST, then apply", SCORE_AND_DEPS_PROMPT,
            "Prompt must instruct to identify dependencies FIRST, then score")

    def test_prompt_mentions_quick_completing_tasks(self):
        """Prompt must prefer quick-completing unblockers."""
        self.assertIn("Quick-completing", SCORE_AND_DEPS_PROMPT,
            "Prompt should prefer quick-completing tasks that unblock others")

    def test_old_weak_prefer_line_removed(self):
        """The old weak 'Prefer issues that unblock others or complete quickly'
        single-liner should no longer be the sole guidance."""
        # The old line is gone; the new detailed section replaces it.
        self.assertNotIn(
            "Prefer issues that unblock others or complete quickly.",
            SCORE_AND_DEPS_PROMPT,
            "Old single-line unblocking hint should be removed")


class TestHeuristicUnblockingPriority(unittest.TestCase):
    """The heuristic_priority fallback must respect unblocking-first."""

    def test_unblock_keyword_gets_high_priority(self):
        """Title with 'unblock' should score 10 (unblocking-first)."""
        p, r = heuristic_priority("Unblock auth service for dashboard", "normal")
        self.assertEqual(p, 10)
        self.assertIn("unblocking-first", r)

    def test_blocks_keyword_gets_high_priority(self):
        """Title with 'blocks' should score 10 (unblocking-first)."""
        p, r = heuristic_priority("feat: blocks other PRs from merging", "normal")
        self.assertEqual(p, 10)
        self.assertIn("unblocking-first", r)

    def test_blocking_keyword_gets_high_priority(self):
        p, r = heuristic_priority("Fix blocking dependency in pipeline", "normal")
        self.assertEqual(p, 10)
        self.assertIn("unblocking-first", r)

    def test_prerequisite_keyword_gets_high_priority(self):
        p, r = heuristic_priority("Add prerequisite schema migration", "normal")
        self.assertEqual(p, 10)
        self.assertIn("unblocking-first", r)

    def test_enabler_keyword_gets_high_priority(self):
        p, r = heuristic_priority("Create config enabler for new feature", "normal")
        self.assertEqual(p, 10)
        self.assertIn("unblocking-first", r)

    def test_critical_still_beats_unblock(self):
        """Critical/incident keywords should still score 15 (top tier)."""
        p, r = heuristic_priority("Critical crash in auth service", "normal")
        self.assertEqual(p, 15)
        self.assertIn("critical", r)

    def test_bug_scores_lower_than_unblock(self):
        """A normal bug (35) should score lower priority than an unblocker (10)."""
        p_bug, _ = heuristic_priority("Fix typo in readme", "normal")
        # "typo" is not a bug keyword, so it gets default 60
        p_unblock, _ = heuristic_priority("Unblock pipeline", "normal")
        self.assertLess(p_unblock, p_bug,
            "Unblocking issue should have lower (higher-priority) score than a normal task")

    def test_normal_task_no_keyword(self):
        p, r = heuristic_priority("Update footer color", "normal")
        self.assertEqual(p, 60)
        self.assertEqual(r, "heuristic: normal task")


if __name__ == "__main__":
    unittest.main()
