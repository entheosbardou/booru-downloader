ALTER TABLE bulk_download_requests
  ADD COLUMN dismissed_at DATETIME(6) DEFAULT NULL,
  ADD KEY bulk_download_visible_history (dismissed_at,id);

INSERT INTO schema_migrations(version) VALUES ('bulk_download_history_v1');
