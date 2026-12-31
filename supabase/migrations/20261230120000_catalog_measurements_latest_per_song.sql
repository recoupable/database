-- Read each song's newest play count directly instead of sorting its whole history.
--
-- The 20260707120000 definitions used DISTINCT ON, which reads every capture of
-- every song in the catalog, so cost grew with each new snapshot. Here each
-- catalog song does one descending probe of the existing (song, platform,
-- metric, captured_at) index, so cost grows with the number of songs only.
--
-- Results are unchanged. UNIQUE (song, platform, metric, captured_at) means a
-- series has exactly one newest capture, and UNIQUE (catalog, song) means each
-- song appears once per catalog. Songs without a measurement are still omitted.
--
-- CREATE OR REPLACE with the same signatures keeps the owner and grants. No
-- table or index is changed. SECURITY INVOKER (default), as before.

CREATE OR REPLACE FUNCTION get_catalog_measurements_aggregate(
  p_catalog uuid,
  p_artist uuid DEFAULT NULL
)
RETURNS TABLE (measured_song_count bigint, total_streams numeric)
LANGUAGE sql
STABLE
AS $$
  SELECT count(*)::bigint, COALESCE(sum(latest.value), 0)::numeric
  FROM catalog_songs cs
  CROSS JOIN LATERAL (
    SELECT sm.value
    FROM song_measurements sm
    WHERE sm.song = cs.song
      AND sm.platform = 'spotify'
      AND sm.metric = 'platform_displayed_play_count'
    ORDER BY sm.captured_at DESC
    LIMIT 1
  ) latest
  WHERE cs.catalog = p_catalog
    AND (
      p_artist IS NULL
      OR EXISTS (
        SELECT 1 FROM song_artists sa
        WHERE sa.song = cs.song AND sa.artist = p_artist
      )
    );
$$;

CREATE OR REPLACE FUNCTION get_catalog_measurements_page(
  p_catalog uuid,
  p_artist uuid DEFAULT NULL,
  p_limit integer DEFAULT 50,
  p_offset integer DEFAULT 0
)
RETURNS TABLE (isrc text, title text, playcount bigint, measured_at timestamptz)
LANGUAGE sql
STABLE
AS $$
  SELECT cs.song, s.name, latest.value, latest.captured_at
  FROM catalog_songs cs
  JOIN songs s ON s.isrc = cs.song
  CROSS JOIN LATERAL (
    SELECT sm.value, sm.captured_at
    FROM song_measurements sm
    WHERE sm.song = cs.song
      AND sm.platform = 'spotify'
      AND sm.metric = 'platform_displayed_play_count'
    ORDER BY sm.captured_at DESC
    LIMIT 1
  ) latest
  WHERE cs.catalog = p_catalog
    AND (
      p_artist IS NULL
      OR EXISTS (
        SELECT 1 FROM song_artists sa
        WHERE sa.song = cs.song AND sa.artist = p_artist
      )
    )
  ORDER BY latest.value DESC, cs.song ASC
  LIMIT p_limit OFFSET p_offset;
$$;
