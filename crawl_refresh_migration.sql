CREATE TABLE crawl_refresh_checkpoints (
  search_id BIGINT NOT NULL,
  `cursor` TEXT,
  page_offset BIGINT NOT NULL,
  page_signature CHAR(64) NOT NULL,
  saved_through BIGINT NOT NULL,
  PRIMARY KEY (search_id),
  CONSTRAINT crawl_refresh_checkpoint_search_fk
    FOREIGN KEY (search_id) REFERENCES collection_sources (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE crawl_refresh_jobs (
  job_id BIGINT NOT NULL,
  complete TINYINT(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (job_id),
  CONSTRAINT crawl_refresh_job_fk
    FOREIGN KEY (job_id) REFERENCES crawl_jobs (job_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
