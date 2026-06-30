-- 004_discussion_replies.sql — org-aware discussion responder (issue #30).
--
-- The discussion responder replies to external (non-org-member) comments on
-- GitHub Discussions in full-mode repos. To guarantee "max 1 bot reply per
-- external comment" and make re-runs idempotent (acceptance #4 + #5), every
-- posted reply is recorded here keyed by (repo, discussion_number, comment_id).
--
-- The per-discussion 4h cooldown is derived from MAX(replied_at) for a given
-- (repo, discussion_number), so no separate cooldown column is needed.
--
-- Idempotent (CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS) so it
-- is safe against a pre-existing legacy database.

BEGIN;

CREATE TABLE IF NOT EXISTS discussion_replies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  discussion_number INTEGER NOT NULL,
  comment_id INTEGER NOT NULL,
  reply_comment_id TEXT,
  replied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(repo, discussion_number, comment_id)
);

CREATE INDEX IF NOT EXISTS idx_dr_repo_discussion
  ON discussion_replies(repo, discussion_number);

COMMIT;
