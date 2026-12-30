"""Latest-per-song catalog measurement reads on disposable PostgreSQL."""
import json
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / 'supabase/migrations'
ORIGINAL = '20260707120000_catalog_measurements_read_functions.sql'
LATEST = '20261230120000_catalog_measurements_latest_per_song.sql'
PREREQUISITES = [
    '20251005210048_create_songs_table.sql',
    '20251005214038_create_catalog_songs_table.sql',
    '20251005220838_create_song_artists_table.sql',
    '20251006120528_update_songs_table_nullable_columns.sql',
    '20260610010000_create_playcount_measurement_store.sql',
]
PROPERTIES = """SELECT json_agg(row_to_json(f) ORDER BY f.proname) FROM (
    SELECT proname, pg_get_function_arguments(oid) AS arguments, pg_get_function_result(oid) AS result,
           proowner::regrole::text AS owner, proacl::text AS grants, provolatile, prosecdef, proisstrict,
           proparallel, proconfig, prolang, procost, prorows
    FROM pg_proc WHERE proname LIKE 'get_catalog_measurements%') f"""
ROLES = ['anon', 'authenticated', 'service_role', 'reader']
SIGNATURES = {'aggregate': 'get_catalog_measurements_aggregate(uuid, uuid)',
              'page': 'get_catalog_measurements_page(uuid, uuid, integer, integer)'}
FIXTURE = (pathlib.Path(__file__).parent / 'catalog_measurements_random.sql').read_text()


class CatalogMeasurements(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='recoup-measure-')
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.cluster = pathlib.Path(cls.tmp.name) / 'pg'
        subprocess.run(['initdb', '-D', str(cls.cluster), '-A', 'trust'], check=True, capture_output=True)
        subprocess.run(['pg_ctl', '-D', str(cls.cluster), '-l', f'{cls.tmp.name}/pg.log',
                        '-o', f"-k {cls.tmp.name} -p 55483 -c listen_addresses=''", '-w', 'start'],
                       check=True, capture_output=True)
        cls.addClassCleanup(cls.stop)
        cls.sql("""CREATE ROLE service_role BYPASSRLS; CREATE ROLE anon; CREATE ROLE authenticated; CREATE ROLE reader;
            CREATE TABLE accounts(id uuid PRIMARY KEY); CREATE TABLE catalogs(id uuid PRIMARY KEY);
            CREATE FUNCTION trigger_set_updated_at() RETURNS trigger LANGUAGE plpgsql AS
              $$ BEGIN NEW.updated_at = now(); RETURN NEW; END $$;""")
        for name in PREREQUISITES:
            cls.sql((MIGRATIONS / name).read_text())
        original = (MIGRATIONS / ORIGINAL).read_text()
        cls.sql(original)
        # The original definitions stay callable as old_* for comparison.
        cls.sql(original.replace('get_catalog_measurements', 'old_catalog_measurements'))
        # Distinctive ownership and grants, so a drop-and-recreate could not pass unnoticed.
        cls.sql("""ALTER FUNCTION get_catalog_measurements_page(uuid, uuid, integer, integer) OWNER TO reader;
            REVOKE EXECUTE ON FUNCTION get_catalog_measurements_aggregate(uuid, uuid) FROM PUBLIC;
            GRANT EXECUTE ON FUNCTION get_catalog_measurements_aggregate(uuid, uuid) TO service_role;""")
        cls.before = json.loads(cls.sql(PROPERTIES))
        cls.access_before = cls.access()
        if (MIGRATIONS / LATEST).exists():
            cls.sql((MIGRATIONS / LATEST).read_text())

    @classmethod
    def stop(cls):
        subprocess.run(['pg_ctl', '-D', str(cls.cluster), '-m', 'immediate', '-w', 'stop'],
                       check=True, capture_output=True)

    @classmethod
    def sql(cls, statement, succeeds=True):
        result = subprocess.run(['psql', '-h', cls.tmp.name, '-p', '55483', '-d', 'postgres',
                                 '-XAtq', '-v', 'ON_ERROR_STOP=1'], input=statement, text=True, capture_output=True)
        if succeeds and result.returncode:
            raise AssertionError(result.stderr)
        return result.stdout.strip() if succeeds else result.stderr

    @classmethod
    def access(cls):
        """Owner, SECURITY DEFINER flag and the roles allowed to execute, per function."""
        result = {}
        for name, signature in SIGNATURES.items():
            owner, definer = cls.sql(f"SELECT proowner::regrole, prosecdef FROM pg_proc WHERE oid = '{signature}'::regprocedure").split('|')
            callers = [r for r in ROLES if cls.sql(f"SELECT has_function_privilege('{r}', '{signature}', 'EXECUTE')") == 't']
            result[name] = {'owner': owner, 'definer': definer, 'callers': callers}
        return result

    def seed(self, seed):
        self.sql(f"SELECT setseed({seed / 1000.0}); {FIXTURE}")

    def measurement_rows_read(self, call):
        """Rows fetched from song_measurements, whichever plan the server picks."""
        plan = json.loads(self.sql(f'EXPLAIN (ANALYZE, FORMAT JSON) SELECT * FROM {call}'))[0]['Plan']
        rows, nodes = 0, [plan]
        while nodes:
            node = nodes.pop()
            nodes += node.get('Plans', [])
            if node.get('Relation Name') == 'song_measurements':
                rows += (node['Actual Rows'] + node.get('Rows Removed by Filter', 0)) * node['Actual Loops']
        return rows

    def test_reads_do_not_grow_with_capture_history(self):
        self.sql("""TRUNCATE songs, catalogs, accounts CASCADE;
            INSERT INTO catalogs VALUES (md5('c')::uuid);
            INSERT INTO songs(isrc, name) SELECT 'S' || i, 'Song' FROM generate_series(1, 200) i;
            INSERT INTO catalog_songs(catalog, song) SELECT md5('c')::uuid, isrc FROM songs;""")
        for captures in [10, 100]:
            self.sql(f"""TRUNCATE song_measurements;
                INSERT INTO song_measurements(song, platform, metric, value, captured_at, data_source)
                  SELECT isrc, 'spotify', 'platform_displayed_play_count', d, timestamptz '2026-01-01' + d * interval '1 day', 'songstats'
                  FROM songs, generate_series(1, {captures}) d;
                ANALYZE;""")
            for call in ["get_catalog_measurements_aggregate(md5('c')::uuid)", "get_catalog_measurements_page(md5('c')::uuid)"]:
                with self.subTest(call=call, captures=captures):
                    # One row per song, however many captures each song has.
                    self.assertEqual(self.measurement_rows_read(call), 200)

    def test_results_match_the_original_on_random_histories(self):
        compared = 0
        for seed in range(1, 26):
            self.seed(seed)
            result = json.loads(self.sql('SELECT row_to_json(r) FROM compare_catalog_measurements() r'))
            self.assertEqual(result['mismatches'], 0, f'seed {seed}: {result}')
            compared += result['rows_compared']
        self.assertGreater(compared, 1000)

    def test_equal_capture_times_cannot_exist_within_a_series(self):
        insert = """INSERT INTO song_measurements(song, platform, metric, value, captured_at, data_source)
            VALUES ('TIE', 'spotify', '{metric}', {value}, '2026-01-01', '{source}');"""
        self.sql("INSERT INTO songs(isrc) VALUES ('TIE') ON CONFLICT DO NOTHING; DELETE FROM song_measurements WHERE song = 'TIE';")
        self.sql(insert.format(metric='platform_displayed_play_count', value=1, source='songstats'))
        self.assertIn('duplicate key', self.sql(
            insert.format(metric='platform_displayed_play_count', value=2, source='apify_spotify_playcount'), succeeds=False))
        self.sql(insert.format(metric='other', value=2, source='songstats'))

    def test_definition_properties_owner_and_grants_are_unchanged(self):
        self.assertEqual(json.loads(self.sql(PROPERTIES)), self.before)

    def test_owner_security_mode_and_callers_are_unchanged(self):
        superuser = self.sql('SELECT current_user')
        self.assertEqual(self.access_before, {
            'aggregate': {'owner': superuser, 'definer': 'f', 'callers': ['service_role']},
            'page': {'owner': 'reader', 'definer': 'f', 'callers': ROLES},
        })
        self.assertEqual(self.access(), self.access_before)
        # Real calls, not only catalog entries. Hosted table grants come from Supabase default privileges.
        self.sql(f"GRANT SELECT ON songs, catalog_songs, song_artists, song_measurements TO {', '.join(ROLES)}")
        for name, signature in SIGNATURES.items():
            for role in ROLES:
                with self.subTest(function=name, role=role):
                    allowed = role in self.access_before[name]['callers']
                    output = self.sql(f"SET ROLE {role}; SELECT count(*) FROM {signature.split('(')[0]}(md5('cat1')::uuid)", succeeds=allowed)
                    if not allowed:
                        self.assertIn('permission denied for function', output)

    def test_browser_roles_still_see_no_rows_through_rls(self):
        self.seed(1)
        self.sql('GRANT SELECT ON songs, catalog_songs, song_artists, song_measurements TO anon')
        page = "SELECT count(*) FROM get_catalog_measurements_page(md5('cat1')::uuid, NULL, NULL, 0)"
        self.assertEqual(self.sql(f'SET ROLE anon; {page}'), '0')
        self.assertGreater(int(self.sql(page)), 0)


if __name__ == '__main__':
    unittest.main()
