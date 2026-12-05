ALTER TABLE post_media
  ADD COLUMN remote_pixel_hash VARCHAR(256) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ADD COLUMN remote_pixel_hash_algorithm VARCHAR(80) CHARACTER SET ascii COLLATE ascii_bin NULL,
  ALGORITHM=INSTANT;
