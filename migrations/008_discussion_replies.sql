-- 008_discussion_replies.sql — discussion reply tracking (issue #30).
--
-- Records which discussion comments the bot has replied to, enabling
-- deduplication (INSERT OR IGNORE) and per-discussion cooldown gating.
--
-- Uses a composite PRIMARY KEY on the business tuple (repo, discussion_number,
-- comment_id) rather than a separate id + UNIQUE constraint.  This ensures
-- INSERT OR IGNORE conflicts on the rowid itself (not merely on an auxiliary
-- index), making the deduplication mechanism robust.

CREATE TABLE IF NOT EXISTS discussion_replies (
  repo TEXT NOT NULL,
  discussion_number INTEGER NOT NULL,
  comment_id INTEGER NOT NULL,
  replied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (repo, discussion_number, comment_id)
);
