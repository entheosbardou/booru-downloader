ALTER TABLE collection_posts ADD COLUMN downloaded TINYINT(1) NOT NULL DEFAULT 0, ALGORITHM=INSTANT;
ALTER TABLE search_counts ADD COLUMN downloaded BIGINT NOT NULL DEFAULT 0, ALGORITHM=INSTANT;

CREATE TABLE download_count_pending (
  post_id BIGINT NOT NULL,
  PRIMARY KEY (post_id),
  CONSTRAINT download_count_pending_post FOREIGN KEY (post_id) REFERENCES posts (id) ON DELETE CASCADE
) ENGINE=InnoDB;
