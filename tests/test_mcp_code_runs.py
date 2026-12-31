"""Run, effect and recovery acceptance against the real Context functions."""
import json
import subprocess
import unittest
from types import SimpleNamespace
from uuid import UUID, uuid4

from mcp_code_fixture import LOCAL_ENV, MIGRATION, SEED, mcp_code_fixture, run

BINDING = "a" * 64
DIGEST = "b" * 64


def literal(value):
    """Quote these synthetic test parameters, including apostrophes in notes."""
    return "null" if value is None else "'" + str(value).replace("'", "''") + "'"


def rpc(name, **args):
    params = ", ".join(f"p_{k} => {literal(v)}" for k, v in args.items())
    return f"set role service_role; select public.{name}({params});"


class McpCodeRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = mcp_code_fixture()
        cls.db = fixture.__enter__()
        cls.addClassCleanup(fixture.__exit__, None, None, None)

    def setUp(self):
        # Independent memberships, reviews and requests without a cluster per test.
        self.case = SimpleNamespace(**self.call(SEED.read_text()))
        self.scope = dict(actor=self.case.actor, owner=self.case.owner, binding=BINDING)

    def sql(self, statement):
        return run(self.db.psql, statement).stdout.strip()

    def call(self, statement):
        return json.loads(self.sql(statement))

    def reject(self, code, statement):
        result = run(self.db.psql, statement, check=False)
        self.assertNotEqual(result.returncode, 0, statement)
        self.assertIn(f"ERROR:  {code}:", result.stderr)

    def admit(self, **overrides):
        args = dict(self.scope, request_key="job:1", digest=DIGEST)
        return rpc("admit_mcp_code_run", **{**args, **overrides})

    def read(self, admission=None, **overrides):
        args = dict(self.scope, run_id=admission["runId"] if admission else None,
                    request_key=None if admission else "job:1")
        return rpc("read_mcp_code_run", **{**args, **overrides})

    def review(self, admission, **overrides):
        args = dict(self.scope, run_id=admission["runId"], lease=admission["lease"],
                    step_key="review-1", request=self.case.request,
                    fingerprint=self.case.fingerprint, note="Check artist's credit")
        return rpc("review_mcp_code_release_case", **{**args, **overrides})

    def finish(self, admission, **overrides):
        args = dict(self.scope, run_id=admission["runId"], lease=admission["lease"], state="completed")
        return rpc("finish_mcp_code_run", **{**args, **overrides})

    def counts(self):
        return self.call(f"""
            select jsonb_build_array(
              (select count(*) from public.mcp_code_runs where owner_id = '{self.case.owner}'),
              (select count(*) from public.mcp_code_run_steps s join public.mcp_code_runs r
                on r.id = s.run_id where r.owner_id = '{self.case.owner}'),
              (select count(*) from public.context_release_case_reviews where owner_id = '{self.case.owner}'));
        """)

    def race(self, first, second, error=None):
        # The first transaction waits until PostgreSQL confirms it is blocking
        # the other session. This exercises actual contention even on a slow CI VM.
        def session():
            return subprocess.Popen(self.db.psql, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, env=LOCAL_ENV)
        with session() as a, session() as b:
            a.stdin.write("begin; " + first + "\n")
            a.stdin.flush()
            first_result = a.stdout.readline()
            b.stdin.write(second + "\n")
            b.stdin.flush()
            _, err = a.communicate("""
                reset role;
                do $$ begin
                  for n in 1..500 loop
                    if exists (select from pg_locks where not granted
                               and pg_backend_pid() = any(pg_blocking_pids(pid))) then
                      return;
                    end if;
                    perform pg_sleep(0.01);
                  end loop;
                  raise exception 'No concurrent wait observed';
                end $$;
                commit;
            """, timeout=12)
            stdout, stderr = b.communicate(timeout=12)
            self.assertEqual(a.returncode, 0, err)
            if error:
                self.assertNotEqual(b.returncode, 0)
                self.assertIn(f"ERROR:  {error}:", stderr)
                return json.loads(first_result), None
            self.assertEqual(b.returncode, 0, stderr)
            return json.loads(first_result), json.loads(stdout)

    def test_concurrent_admission_and_review_dispatch_once(self):
        admitted, recovery = self.race(self.admit(), self.admit())
        UUID(admitted["lease"])
        UUID(admitted["runId"])
        self.assertEqual(recovery, dict(runId=admitted["runId"], state="running", steps=[]))
        self.assertEqual(self.call(self.read(admitted)), recovery)
        self.assertEqual(self.call(self.read()), recovery)
        review = self.review(admitted)
        step, duplicate = self.race(review, review)
        self.assertEqual(step, duplicate)
        self.assertEqual(set(step), {"stepId", "state", "receiptRef", "readbackRef"})
        self.assertEqual(step["state"], "saved")
        for key in ("stepId", "receiptRef", "readbackRef"):
            UUID(step[key])
        self.assertEqual(self.counts(), [1, 1, 1])
        saved = self.call(rpc("read_context_release_case_review", actor=self.case.actor,
                              owner=self.case.owner, review=step["readbackRef"]))
        self.assertEqual(saved["actor_id"], self.case.actor)
        self.assertEqual(saved["snapshot"]["request_id"], self.case.request)
        self.assertEqual(saved["note"], "Check artist's credit")
        self.assertEqual(saved["decision"], "needs_changes")
        self.assertEqual(saved["state"], "saved")
        direct = rpc("review_context_release_case", actor=self.case.actor, owner=self.case.owner,
                     request=self.case.request, fingerprint=self.case.fingerprint, decision="needs_changes",
                     note=saved["note"], key="mcp-code:" + step["receiptRef"])
        self.assertEqual(self.call(direct), saved)
        self.assertEqual(self.counts(), [1, 1, 1])

    def test_conflicting_program_or_step_input_never_replaces_winner(self):
        admitted, _ = self.race(self.admit(), self.admit(digest="f" * 64), error="23505")
        saved, _ = self.race(self.review(admitted), self.review(admitted, note="different"), error="23505")
        for change in (dict(note="Check artist’s credit"), dict(note="check artist's credit"),
                       dict(fingerprint="f" * 64), dict(request=self.case.second_request)):
            self.reject("23505", self.review(admitted, **change))
        self.assertEqual(self.call(self.review(admitted)), saved)
        self.assertEqual(self.counts(), [1, 1, 1])

    def test_finish_and_revocation_serialize_with_dispatch(self):
        admitted = self.call(self.admit())
        saved, finished = self.race(self.review(admitted), self.finish(admitted))
        self.assertEqual(finished, dict(runId=admitted["runId"], state="completed", steps=[saved]))
        next_run = self.call(self.admit(request_key="next"))
        closed, _ = self.race(self.finish(next_run), self.review(next_run), error="40001")
        self.assertEqual(closed["steps"], [])
        last = self.call(self.admit(request_key="last"))
        _, removed = self.race(self.review(last), f"""
            delete from public.account_organization_ids
              where account_id = '{self.case.actor}' and organization_id = '{self.case.owner}'
              returning 'true';
        """)
        self.assertTrue(removed)
        self.reject("42501", self.review(last, step_key="late"))
        self.reject("42501", self.read(last))
        self.assertEqual(self.counts(), [3, 2, 2])

    def test_role_grants_and_scoped_access(self):
        for role in ("anon", "authenticated", "service_role"):
            for table in ("mcp_code_runs", "mcp_code_run_steps"):
                self.assertEqual(self.sql(f"""
                    select relrowsecurity and not has_table_privilege(
                      '{role}',oid,'select,insert,update,delete,truncate,references,trigger')
                    from pg_class where oid = 'public.{table}'::regclass;
                """), "t")
            self.assertEqual(self.sql(f"""
                select count(*) from pg_proc where pronamespace = 'public'::regnamespace
                  and proname like '%mcp_code_%' and has_function_privilege('{role}',oid,'execute')
            """), "4" if role == "service_role" else "0")
        for role in ("anon", "authenticated"):
            self.reject("42501", self.admit().replace("service_role", role))
        self.reject("42501", self.admit(actor=self.case.outside_actor))
        missing = str(uuid4())
        self.reject("42501", self.admit(actor=missing, owner=missing))
        self.assertEqual(self.counts(), [0, 0, 0])
        admitted = self.call(self.admit())
        self.reject("42501", self.review(admitted, request=self.case.other_request,
                                         fingerprint=self.case.other_fingerprint))
        self.reject("42501", self.read(run_id=str(uuid4()), request_key=None))
        for change in (dict(binding="c" * 64), dict(actor=self.case.coworker)):
            self.reject("42501", self.read(admitted, **change))
            self.reject("42501", self.read(**change))
            self.reject("42501", self.review(admitted, **change))
            self.reject("42501", self.finish(admitted, **change))
            separate = self.call(self.admit(**change))
            self.assertNotEqual(separate["runId"], admitted["runId"])
            self.assertEqual(self.call(self.read(**change))["runId"], separate["runId"])
        self.reject("42501", self.read(admitted, owner=self.case.other_owner))
        self.reject("42501", self.review(admitted, owner=self.case.other_owner))
        self.reject("42501", self.finish(admitted, owner=self.case.other_owner))
        other_admission = self.call(self.admit(owner=self.case.other_owner))
        for lease in (None, str(uuid4()), other_admission["lease"]):
            self.reject("42501", self.review(admitted, lease=lease))
            self.reject("42501", self.finish(admitted, lease=lease))
        self.assertEqual(self.counts(), [3, 0, 0])
        first = self.call(self.review(admitted))
        other = self.call(self.review(other_admission, owner=self.case.other_owner, request=self.case.other_request,
                                      fingerprint=self.case.other_fingerprint))
        self.assertNotEqual(first, other)
        self.assertEqual(self.call(self.read())["steps"], [first])
        self.assertEqual(self.call(self.read(owner=self.case.other_owner))["steps"], [other])
        self.reject("42501", rpc("read_context_release_case_review", actor=self.case.actor,
                                 owner=self.case.other_owner, review=first["readbackRef"]))

    def test_recover_two_commits_after_restart_and_migration_replay(self):
        admitted = self.call(self.admit())
        first = self.call(self.review(admitted))
        second = self.call(self.review(admitted, step_key="review-2", request=self.case.second_request,
                                       fingerprint=self.case.second_fingerprint, note=""))
        # No finish or retained response. A new process must recover both steps in order.
        socket = self.db.connection["host"]
        run(["pg_ctl", "-D", f"{socket}/pg", "-m", "fast", "-l", f"{socket}/postgres.log", "-w", "restart"])
        expected = dict(runId=admitted["runId"], state="running", steps=[first, second])
        self.assertEqual(self.call(self.read()), expected)
        self.assertEqual(self.call(self.admit()), expected)
        self.sql(MIGRATION.read_text())
        self.assertEqual(self.call(self.read(admitted)), expected)
        for step, request in ((first, self.case.request), (second, self.case.second_request)):
            receipt = self.call(rpc("read_context_release_case_review", actor=self.case.actor,
                                    owner=self.case.owner, review=step["readbackRef"]))
            self.assertEqual(receipt["snapshot"]["request_id"], request)
        self.assertEqual(self.counts(), [1, 2, 2])
        self.assertEqual(self.call(self.finish(admitted, state="failed")), dict(expected, state="failed"))
        self.assertEqual(self.call(self.admit()), dict(expected, state="failed"))
        self.assertEqual(self.counts(), [1, 2, 2])

    def test_rollback_after_domain_write_preserves_earlier_receipts(self):
        admitted = self.call(self.admit())
        saved = self.call(self.review(admitted))
        second = self.review(admitted, step_key="two", note="second")
        # Fail *after* the real review was inserted. A separate commit would leave an orphan.
        self.reject("PT001", """
            begin;
            create function pg_temp.reject_step() returns trigger language plpgsql as $$
            begin
              if exists (select from public.context_release_case_reviews where id = new.review_id) then
                raise exception 'injected failure' using errcode = 'PT001';
              end if;
              raise exception 'missing domain write';
            end $$;
            create trigger reject_step before insert on public.mcp_code_run_steps
              for each row execute function pg_temp.reject_step();
        """ + second)
        self.assertEqual(self.call(self.read())["steps"], [saved])
        self.assertEqual(self.counts(), [1, 1, 1])
        retry = self.call(second)
        self.assertEqual(self.call(self.read())["steps"], [saved, retry])
        self.assertEqual(self.counts(), [1, 2, 2])

    def test_expiry_before_or_after_effect_is_unknown_without_redispatch(self):
        for key, dispatched in (("before", False), ("after", True)):
            admitted = self.call(self.admit(request_key=key))
            steps = [self.call(self.review(admitted))] if dispatched else []
            self.sql(f"""update public.mcp_code_runs set lease_expires_at = clock_timestamp() - interval '1 second'
                         where id = '{admitted["runId"]}';""")
            self.reject("40001", self.review(admitted, step_key="late"))
            expected = dict(runId=admitted["runId"], state="unknown", steps=steps)
            self.assertEqual(self.call(self.admit(request_key=key)), expected)
            self.assertEqual(self.call(self.read(admitted)), expected)
            self.assertEqual(self.call(self.finish(admitted)), expected)
            self.reject("23505", self.admit(request_key=key, digest="d" * 64))
        self.assertEqual(self.counts(), [2, 1, 1])

    def test_terminal_states_require_the_lease_and_never_reopen(self):
        for state in ("completed", "failed", "unknown"):
            admitted = self.call(self.admit(request_key=state))
            expected = dict(runId=admitted["runId"], state=state, steps=[])
            self.assertEqual(self.call(self.finish(admitted, state=state)), expected)
            self.assertEqual(self.call(self.finish(admitted, state=state)), expected)
            self.assertEqual(self.call(self.admit(request_key=state)), expected)
            self.reject("40001", self.review(admitted))
            self.reject("42501", self.finish(admitted, state=state, lease=str(uuid4())))
            if state == "completed":
                self.reject("23505", self.finish(admitted, state="failed"))
        self.assertEqual(self.counts(), [3, 0, 0])

    def test_revocation_and_withdrawal_block_recovery_and_new_effects(self):
        admitted = self.call(self.admit())
        step = self.call(self.review(admitted))
        c = self.case
        self.sql(f"""delete from public.account_organization_ids
                     where account_id = '{c.actor}' and organization_id = '{c.owner}';""")
        for command in (self.admit(), self.read(), self.read(admitted), self.review(admitted),
                        self.review(admitted, step_key="blocked"), self.finish(admitted)):
            self.reject("42501", command)
        self.sql(f"""insert into public.account_organization_ids(account_id,organization_id)
                     values ('{c.actor}', '{c.owner}');""")
        self.assertEqual(self.call(self.read())["steps"], [step])
        self.sql(f"""select public.withdraw_context_source('{c.owner}', id)
                     from public.context_sources where owner_id = '{c.owner}' and source_url like '%AAAA'""")
        direct = self.call(rpc("read_context_release_case_review", actor=c.actor, owner=c.owner,
                               review=step["readbackRef"]))
        self.assertEqual(direct["state"], "unavailable")
        for command in (self.admit(), self.read(), self.read(admitted), self.review(admitted),
                        self.review(admitted, note="different"), self.finish(admitted)):
            self.reject("42501", command)
        self.assertEqual(self.counts(), [1, 1, 1])

    def test_stale_and_incomplete_evidence(self):
        admitted = self.call(self.admit())
        c = self.case
        self.sql(f"""update public.context_documents set revision = revision + 1 where owner_id = '{c.owner}'""")
        self.reject("40001", self.review(admitted))
        self.sql(f"""delete from public.context_release_track_slots where owner_id = '{c.owner}'""")
        current = self.call(rpc("read_context_release_case", actor=c.actor, owner=c.owner, request=c.request))
        self.assertFalse(current["reviewable"])
        self.reject("22023", self.review(admitted, fingerprint=current["fingerprint"]))
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_bounds_and_exactly_one_locator(self):
        for value in ("", "x" * 129, "invalid/character", "space here", "é", "key\n", None):
            self.reject("22023", self.admit(request_key=value))
        for value in (None, "A" * 64, "x" * 64, "0" * 63, "1" * 65):
            self.reject("22023", self.admit(binding=value))
            self.reject("22023", self.admit(digest=value))
        self.assertEqual(self.counts(), [0, 0, 0])
        admitted = self.call(self.admit(request_key="A.b_2:-" + "0" * 121))
        self.reject("22023", self.read(request_key=None))
        self.reject("22023", self.read(admitted, request_key="some"))
        self.reject("22023", self.read(request_key=""))
        for state in (None, "running", "saved"):
            self.reject("22023", self.finish(admitted, state=state))
        for args in (dict(step_key=None), dict(step_key=""), dict(step_key="k" * 129),
                     dict(step_key="a/b"), dict(fingerprint=None), dict(fingerprint="A" * 64),
                     dict(request=None), dict(note=None), dict(note="n" * 2001)):
            self.reject("22023", self.review(admitted, **args))
        self.assertEqual(self.counts(), [1, 0, 0])
        steps = [self.call(self.review(admitted, step_key=str(i) * 128, note="n" * 2000)) for i in range(8)]
        self.reject("22023", self.review(admitted, step_key="ninth"))
        self.assertEqual(self.call(self.review(admitted, step_key="0" * 128, note="n" * 2000)), steps[0])
        self.assertEqual(self.call(self.finish(admitted))["steps"], steps)
        self.assertEqual(self.counts(), [1, 8, 8])
