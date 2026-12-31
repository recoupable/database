-- Random synthetic histories. The caller runs setseed() first in the same session.
TRUNCATE songs, catalogs, accounts CASCADE;
INSERT INTO accounts SELECT md5('artist' || i)::uuid FROM generate_series(1, 4) i;
INSERT INTO catalogs SELECT md5('cat' || i)::uuid FROM generate_series(1, 4) i;
-- Some titles are NULL; mixed-case ISRCs exercise the ordering tiebreak.
INSERT INTO songs(isrc, name)
  SELECT CASE WHEN random() < 0.5 THEN 'us' ELSE 'US' END || '-' || i, CASE WHEN random() < 0.8 THEN 'Song ' || i END
  FROM generate_series(1, 60) i;
-- Songs overlap between catalogs 1-3; catalog 4 stays empty.
INSERT INTO catalog_songs(catalog, song)
  SELECT md5('cat' || c)::uuid, isrc FROM songs, generate_series(1, 3) c WHERE random() < 0.5 ORDER BY random();
-- Zero to three artists per song; artist 4 is never linked.
INSERT INTO song_artists(song, artist)
  SELECT isrc, md5('artist' || a)::uuid FROM songs, generate_series(1, 3) a WHERE random() < 0.4;
-- Up to 12 captures per series in random insert order, with other platforms and
-- metrics interleaved. The narrow value range forces equal play counts, and
-- captures at the same instant occur across songs, platforms and metrics.
WITH series AS (
  SELECT isrc, platform, metric, floor(random() * 13)::int AS captures
  FROM songs, (VALUES ('spotify', 'platform_displayed_play_count'), ('spotify', 'other_metric'),
                      ('tiktok', 'platform_displayed_play_count')) k(platform, metric)
  WHERE random() < 0.8
)
INSERT INTO song_measurements(song, platform, metric, value, captured_at, data_source)
  SELECT isrc, platform, metric, floor(random() * 8)::bigint * 1000000000000,
         CASE WHEN random() < 0.02 THEN 'infinity' ELSE timestamptz '2026-01-01' + floor(random() * 30) * interval '1 day' END,
         (ARRAY['songstats', 'apify_spotify_playcount', 'granted_analytics'])[1 + floor(random() * 3)::int]
  FROM series, generate_series(1, captures) ORDER BY random()
  ON CONFLICT DO NOTHING;
ANALYZE;

-- Compares ordered pages and totals for every catalog, artist, limit and offset.
CREATE OR REPLACE FUNCTION compare_catalog_measurements()
RETURNS TABLE (comparisons bigint, rows_compared bigint, mismatches bigint) LANGUAGE sql AS $$
  WITH scope AS (
    SELECT c.id AS catalog, a.id AS artist
    FROM (SELECT id FROM catalogs UNION ALL SELECT md5('missing')::uuid UNION ALL SELECT NULL) c,
         (SELECT id FROM accounts UNION ALL SELECT NULL) a
  ), pages AS (
    SELECT (SELECT json_agg(p) FROM get_catalog_measurements_page(catalog, artist, l, o) p) AS new,
           (SELECT json_agg(p) FROM old_catalog_measurements_page(catalog, artist, l, o) p) AS old
    FROM scope, (VALUES (50, 0), (7, 0), (7, 7), (1, 3), (0, 0), (NULL, 0), (50, 1000)) w(l, o)
    UNION ALL
    SELECT (SELECT json_agg(p) FROM get_catalog_measurements_aggregate(catalog, artist) p),
           (SELECT json_agg(p) FROM old_catalog_measurements_aggregate(catalog, artist) p)
    FROM scope
  )
  SELECT count(*), sum(coalesce(json_array_length(old), 0))::bigint,
         count(*) FILTER (WHERE new::text IS DISTINCT FROM old::text) FROM pages;
$$;
