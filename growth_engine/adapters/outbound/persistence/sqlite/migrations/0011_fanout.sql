-- Fan-out: fb_venho and ig_venho revisions are derived from the fb_hanoi revision of the same slot.
-- One row per derived child revision; publishing requires the parent's current, approved revision
-- to be the one this row names.
CREATE TABLE fanout_links (
  child_revision_id  TEXT PRIMARY KEY REFERENCES delivery_revisions(id),
  child_delivery_id  TEXT NOT NULL REFERENCES deliveries(id),
  parent_delivery_id TEXT NOT NULL REFERENCES deliveries(id),
  parent_revision_id TEXT NOT NULL REFERENCES delivery_revisions(id),
  created_at         INTEGER NOT NULL
);
CREATE INDEX fanout_links_child ON fanout_links(child_delivery_id);
CREATE INDEX fanout_links_parent ON fanout_links(parent_delivery_id, parent_revision_id);
CREATE TRIGGER no_fanout_link_update BEFORE UPDATE ON fanout_links
BEGIN SELECT RAISE(ABORT, 'fanout_link_is_append_only'); END;
CREATE TRIGGER no_fanout_link_delete BEFORE DELETE ON fanout_links
BEGIN SELECT RAISE(ABORT, 'fanout_link_is_append_only'); END;
