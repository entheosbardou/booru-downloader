CREATE TABLE bulk_download_requests (
  id BIGINT NOT NULL AUTO_INCREMENT,
  collection_id BIGINT NOT NULL,
  search_id BIGINT DEFAULT NULL,
  active_scope VARCHAR(32) CHARACTER SET ascii DEFAULT NULL,
  label TEXT NOT NULL,
  storage_root_id BIGINT NOT NULL,
  destination_folder TEXT NOT NULL,
  collection_name VARCHAR(191) DEFAULT NULL,
  status ENUM('queueing','done','cancelled') NOT NULL,
  scanned BIGINT NOT NULL DEFAULT 0,
  enqueued BIGINT NOT NULL DEFAULT 0,
  already_saved BIGINT NOT NULL DEFAULT 0,
  already_queued BIGINT NOT NULL DEFAULT 0,
  errors BIGINT NOT NULL DEFAULT 0,
  unavailable_sources INT NOT NULL DEFAULT 0,
  created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  last_batch_at DATETIME(6) DEFAULT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY bulk_download_active_scope (active_scope),
  KEY bulk_download_status_turn (status,last_batch_at,id),
  CONSTRAINT bulk_download_collection_fk
    FOREIGN KEY (collection_id) REFERENCES collections (id) ON DELETE CASCADE,
  CONSTRAINT bulk_download_search_fk
    FOREIGN KEY (search_id) REFERENCES collection_sources (id) ON DELETE CASCADE,
  CONSTRAINT bulk_download_root_fk
    FOREIGN KEY (storage_root_id) REFERENCES storage_roots (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

CREATE TABLE bulk_download_sources (
  id BIGINT NOT NULL AUTO_INCREMENT,
  request_id BIGINT NOT NULL,
  search_id BIGINT NOT NULL,
  source_subdir VARCHAR(512) NOT NULL,
  through_key BIGINT NOT NULL,
  after_key BIGINT NOT NULL DEFAULT 0,
  last_batch_at DATETIME(6) DEFAULT NULL,
  done TINYINT(1) NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  UNIQUE KEY bulk_download_request_search (request_id,search_id),
  KEY bulk_download_source_turn (request_id,done,last_batch_at,id),
  CONSTRAINT bulk_download_source_request_fk
    FOREIGN KEY (request_id) REFERENCES bulk_download_requests (id) ON DELETE CASCADE,
  CONSTRAINT bulk_download_source_search_fk
    FOREIGN KEY (search_id) REFERENCES collection_sources (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;

ALTER TABLE jobs
  ADD COLUMN bulk_download_source_id BIGINT DEFAULT NULL,
  ADD KEY jobs_dispatch_head (search_id,kind,status,cancel,priority DESC,id,available_at),
  ADD CONSTRAINT jobs_bulk_download_source_fk
    FOREIGN KEY (bulk_download_source_id) REFERENCES bulk_download_sources (id) ON DELETE SET NULL;

INSERT INTO schema_migrations(version) VALUES ('bulk_downloads_v1');
