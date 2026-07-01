-- 008_discussion_replies.sql — discussion reply dedup table (issue #30).
--
-- Tracks which external discussion comments the bot has replied to,
-- preventing duplicate replies. One row per posted bot reply.

BEGIN;

CREATE TABLE IF NOT EXISTS discussion_replies (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  repo TEXT NOT NULL,
  discussion_number INTEGER NOT NULL,
  comment_id INTEGER NOT NULL,
  replied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(repo, discussion_number, comment_id)
);

CREATE INDEX IF NOT EXISTS idx_discussion_replies_repo
  ON discussion_replies(repo, replied_at);

CREATE INDEX IF NOT EXISTS idx_discussion_replies_cooldown
  ON discussion_replies(repo, discussion_number, replied_at);

COMMIT;
