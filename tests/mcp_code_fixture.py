"""One local-only PostgreSQL fixture for SQL and API integration tests."""
import json
import os
import secrets
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from types import SimpleNamespace

from test_release_cases import BOOTSTRAP, MIGRATIONS, ROOT

MIGRATION = ROOT / "supabase/migrations/20261229053000_mcp_code_runs.sql"
SEED = ROOT / "tests/mcp_code_fixture.sql"


# Never inherit PGHOSTADDR, PGSERVICE, PGOPTIONS or PGPASSWORD.
LOCAL_ENV = {"PATH": os.environ["PATH"], "LC_ALL": "C", "PGCLIENTENCODING": "UTF8"}


def run(args, statement=None, *, check=True):
    result = subprocess.run(args, input=statement, capture_output=True, text=True, env=LOCAL_ENV,
                            encoding="utf-8", timeout=30)
    if check and result.returncode:
        raise AssertionError(result.stderr or result.stdout)
    return result


@contextmanager
def mcp_code_fixture():
    with tempfile.TemporaryDirectory(prefix="mcp-code-", dir="/tmp") as socket:
        cluster = f"{socket}/pg"
        port = 49152 + secrets.randbelow(16384)
        run(["initdb", "-D", cluster, "-U", "postgres", "-A", "trust", "--no-sync",
             "--wal-segsize=1", "--locale=C", "--encoding=UTF8"])
        ctl = ["pg_ctl", "-D", cluster, "-w"]
        options = (f"-k {socket} -p {port} -c listen_addresses='' -c unix_socket_permissions=0700 "
                   "-c shared_buffers=4MB -c max_connections=10 -c max_parallel_workers=0 "
                   "-c jit=off -c statement_timeout=20s -c lock_timeout=10s")
        run(ctl + ["-l", f"{socket}/postgres.log", "-o", options, "start"])
        try:
            psql = ["psql", "-XqAt", "-h", socket, "-p", str(port), "-U", "postgres",
                    "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose"]
            run(psql, BOOTSTRAP)
            for migration in MIGRATIONS:
                run(psql, (ROOT / "supabase/migrations" / migration).read_text())
            run(psql, MIGRATION.read_text())
            data = json.loads(run(psql, SEED.read_text()).stdout)
            connection = dict(host=socket, port=port, user="postgres", database="postgres")
            yield SimpleNamespace(psql=psql, connection=connection, **data)
        finally:
            run(ctl + ["-m", "fast", "stop"])


if __name__ == "__main__":
    # A local API harness reads one JSON line and closes stdin after its last query.
    with mcp_code_fixture() as db:
        print(json.dumps(vars(db)), flush=True)
        for _ in sys.stdin:
            pass
