-- ---------------------------------------------------------------------------
-- rev008.sql — synthetic pre-009 data fixture (server-runtime-reliability 5.1)
-- ---------------------------------------------------------------------------
--
-- Purpose: representative rows in the REVISION-008 schema so the migration
-- tests (tests/migrations/test_alembic_mysql.py) can verify the data
-- transforms of revisions 009 (hash-only API keys) and 010
-- (html_chunks unique (session, page, scroll index)) against MySQL 8.
--
-- The SCHEMA is NOT part of this fixture — the test produces it with
-- `alembic upgrade 008` first. This file is INSERTs only.
--
-- Coverage:
--   * clients
--       - 11111111-1111-4111-8111-111111111111: legacy plaintext key,
--         api_key_hash NULL (the row 009 lazily migrates and 009 hashes),
--         no cloud binding.
--       - 22222222-2222-4222-8222-222222222222: legacy plaintext key,
--         api_key_hash NULL, WITH pagepocket binding fields set (pro plan).
--       - 33333333-3333-4333-8333-333333333333: lazily migrated on first
--         auth after 008 — api_key_hash already set while plaintext is
--         still kept until rotation (the mixed state 008 documents).
--         Stored hash = SHA-256 of its plaintext key.
--     All keys/hashes are synthetic; no production data.
--   * html_chunks with duplicate (session_id, page_url_hash, scroll_index)
--     triples. At rev008 the uq_html_chunks_dedup index is unique on
--     (session, page, scroll, CONTENT HASH), so same-slot rows must differ
--     in content_hash to be insertable — 010 collapses them, keeping the
--     row with the latest uploaded_at (id DESC tiebreak).
--   * sessions (one per client) and a few resources, so FK targets exist
--     and the transforms run against a realistic shape.
--
-- Loader contract (the test's fixture loader relies on this):
--   * exactly one INSERT statement per line, each terminated by ';'
--   * no ';' and no quote characters inside any value
--   * INSERT ORDER clients -> sessions -> resources -> html_chunks
--     (FK dependency order)
--   * client INSERTs keep the column order (id, api_key, ...) — the test
--     parses (id, api_key) pairs from these lines to verify the 009 hash
--     transform against the original keys.
-- ---------------------------------------------------------------------------

-- Clients: pre-009 layout — plaintext api_key, api_key_hash mostly NULL.
INSERT INTO clients (id, api_key, name, created_at, extension_instance_id, pagepocket_user_id, pagepocket_plan, pagepocket_linked_at, last_auth_at, api_key_hash) VALUES ('11111111-1111-4111-8111-111111111111', 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90', 'rev008 fixture legacy client', '2026-11-01 09:00:00', NULL, NULL, NULL, NULL, '2026-11-01 10:00:00', NULL);
INSERT INTO clients (id, api_key, name, created_at, extension_instance_id, pagepocket_user_id, pagepocket_plan, pagepocket_linked_at, last_auth_at, api_key_hash) VALUES ('22222222-2222-4222-8222-222222222222', 'b2c3d4e5f60718293a4b5c6d7e8f901ab2c3d4e5f60718293a4b5c6d7e8f901a', 'rev008 fixture bound client', '2026-11-02 09:00:00', 'rev008-fixture-ext-2', 'pp-user-22222222', 'pro', '2026-11-02 11:30:00', '2026-11-02 12:00:00', NULL);
INSERT INTO clients (id, api_key, name, created_at, extension_instance_id, pagepocket_user_id, pagepocket_plan, pagepocket_linked_at, last_auth_at, api_key_hash) VALUES ('33333333-3333-4333-8333-333333333333', 'c3d4e5f60718293a4b5c6d7e8f901a2bc3d4e5f60718293a4b5c6d7e8f901a2b', 'rev008 fixture lazily-migrated client', '2026-11-03 09:00:00', NULL, NULL, NULL, NULL, NULL, '14f6b7b343586c8976e344d36794193963d1895cc7049d2b0efadc0f93293fef');

-- Sessions: one per client.
INSERT INTO sessions (id, client_id, url, status, options, html_chunks, resources_discovered, resources_received, total_size, created_at, updated_at, finalized_at, expires_at, zip_path, filename_map, assembly_phase, assembly_progress_pct, error_message, pagepocket_user_id, cloud_status, cloud_page_id, cloud_error, pagepocket_plan) VALUES ('aaaaaaaa-0000-4000-8000-000000000001', '11111111-1111-4111-8111-111111111111', 'https://example.invalid/article', 'assembling', '{"retentionDays":7}', 5, 7, 2, 4096, '2026-11-04 09:55:00', '2026-11-04 10:06:00', '2026-11-04 10:06:30', '2026-12-15 00:00:00', NULL, '{"https://example.invalid/static/style.css":"style.css"}', 'merging_html', 25, NULL, NULL, NULL, NULL, NULL, NULL);
INSERT INTO sessions (id, client_id, url, status, options, html_chunks, resources_discovered, resources_received, total_size, created_at, updated_at, finalized_at, expires_at, zip_path, filename_map, assembly_phase, assembly_progress_pct, error_message, pagepocket_user_id, cloud_status, cloud_page_id, cloud_error, pagepocket_plan) VALUES ('aaaaaaaa-0000-4000-8000-000000000002', '22222222-2222-4222-8222-222222222222', 'https://example.invalid/gallery', 'scraping', '{"retentionDays":14}', 4, 3, 1, 2048, '2026-11-04 10:09:00', '2026-11-04 10:20:00', NULL, '2026-12-15 00:00:00', NULL, NULL, NULL, NULL, NULL, 'pp-user-22222222', NULL, NULL, NULL, 'pro');

-- Resources: two for session 1, one for session 2.
INSERT INTO resources (id, session_id, original_url, url_hash, local_path, storage_path, content_type, size, uploaded_at) VALUES ('bbbbbbbb-0000-4000-8000-000000000001', 'aaaaaaaa-0000-4000-8000-000000000001', 'https://example.invalid/static/style.css', '0000000000000000000000000000000000000000000000000000000000000001', 'static/style.css', '/storage/rev008-fixture/session-1/resources/style.css', 'text/css', 1024, '2026-11-04 09:58:00');
INSERT INTO resources (id, session_id, original_url, url_hash, local_path, storage_path, content_type, size, uploaded_at) VALUES ('bbbbbbbb-0000-4000-8000-000000000002', 'aaaaaaaa-0000-4000-8000-000000000001', 'https://example.invalid/static/logo.png', '0000000000000000000000000000000000000000000000000000000000000002', 'static/logo.png', '/storage/rev008-fixture/session-1/resources/logo.png', 'image/png', 2048, '2026-11-04 09:59:00');
INSERT INTO resources (id, session_id, original_url, url_hash, local_path, storage_path, content_type, size, uploaded_at) VALUES ('bbbbbbbb-0000-4000-8000-000000000003', 'aaaaaaaa-0000-4000-8000-000000000002', 'https://example.invalid/static/thumb.jpg', '0000000000000000000000000000000000000000000000000000000000000003', 'static/thumb.jpg', '/storage/rev008-fixture/session-2/resources/thumb.jpg', 'image/jpeg', 512, '2026-11-04 10:10:00');

-- html_chunks — session 1, MAIN page (page_url_hash 'main').
-- Slot (session-1, main, scroll 0): duplicate rows — 010 keeps the
-- most recently uploaded (10:05:00, id ...c2).
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('cccccccc-0000-4000-8000-0000000000c1', 'aaaaaaaa-0000-4000-8000-000000000001', 'main', NULL, 'main', 0, '0000000000000000000000000000000000000000000000000000000000000001', '/storage/rev008-fixture/session-1/main-0-a.html', 512, '2026-11-04 10:00:00');
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('cccccccc-0000-4000-8000-0000000000c2', 'aaaaaaaa-0000-4000-8000-000000000001', 'main', NULL, 'main', 0, '0000000000000000000000000000000000000000000000000000000000000002', '/storage/rev008-fixture/session-1/main-0-b.html', 513, '2026-11-04 10:05:00');
-- Slot (session-1, main, scroll 1): duplicate rows — 010 keeps ...c4.
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('cccccccc-0000-4000-8000-0000000000c3', 'aaaaaaaa-0000-4000-8000-000000000001', 'main', NULL, 'main', 1, '0000000000000000000000000000000000000000000000000000000000000003', '/storage/rev008-fixture/session-1/main-1-a.html', 321, '2026-11-04 10:01:00');
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('cccccccc-0000-4000-8000-0000000000c4', 'aaaaaaaa-0000-4000-8000-000000000001', 'main', NULL, 'main', 1, '0000000000000000000000000000000000000000000000000000000000000004', '/storage/rev008-fixture/session-1/main-1-b.html', 432, '2026-11-04 10:06:00');
-- Slot (session-1, main, scroll 2): single row, no duplicate.
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('cccccccc-0000-4000-8000-0000000000c5', 'aaaaaaaa-0000-4000-8000-000000000001', 'main', NULL, 'main', 2, '0000000000000000000000000000000000000000000000000000000000000005', '/storage/rev008-fixture/session-1/main-2-a.html', 87, '2026-11-04 10:02:00');

-- html_chunks — session 2, LINKED page (16-hex page_url_hash).
-- Slot (session-2, a1b2c3d4e5f60718, scroll 0): TRIPLE duplicate —
-- 010 keeps ...d2 (uploaded 10:20:00, latest of the three).
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('dddddddd-0000-4000-8000-0000000000d1', 'aaaaaaaa-0000-4000-8000-000000000002', 'linked', 'https://example.invalid/gallery/detail', 'a1b2c3d4e5f60718', 0, '0000000000000000000000000000000000000000000000000000000000000006', '/storage/rev008-fixture/session-2/linked-0-a.html', 700, '2026-11-04 10:10:00');
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('dddddddd-0000-4000-8000-0000000000d2', 'aaaaaaaa-0000-4000-8000-000000000002', 'linked', 'https://example.invalid/gallery/detail', 'a1b2c3d4e5f60718', 0, '0000000000000000000000000000000000000000000000000000000000000007', '/storage/rev008-fixture/session-2/linked-0-b.html', 701, '2026-11-04 10:20:00');
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('dddddddd-0000-4000-8000-0000000000d3', 'aaaaaaaa-0000-4000-8000-000000000002', 'linked', 'https://example.invalid/gallery/detail', 'a1b2c3d4e5f60718', 0, '0000000000000000000000000000000000000000000000000000000000000008', '/storage/rev008-fixture/session-2/linked-0-c.html', 702, '2026-11-04 10:15:00');
-- Slot (session-2, a1b2c3d4e5f60718, scroll 1): single row.
INSERT INTO html_chunks (id, session_id, page_type, page_url, page_url_hash, scroll_index, content_hash, storage_path, size, uploaded_at) VALUES ('dddddddd-0000-4000-8000-0000000000d4', 'aaaaaaaa-0000-4000-8000-000000000002', 'linked', 'https://example.invalid/gallery/detail', 'a1b2c3d4e5f60718', 1, '0000000000000000000000000000000000000000000000000000000000000009', '/storage/rev008-fixture/session-2/linked-1-a.html', 90, '2026-11-04 10:11:00');
