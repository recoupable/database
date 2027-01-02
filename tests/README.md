# Spotify onboarding transaction tests

Run against disposable local PostgreSQL, without hosted credentials:

```sh
python3 -m unittest discover -s tests -p 'test_spotify_onboarding.py'
```

`initdb`, `pg_ctl`, and `psql` must be on PATH from the same installation. The runner creates a temporary cluster with a Unix socket and no TCP listener, then stops and removes it. It uses synthetic records and a minimal fixture schema plus the actual profile-normalization trigger migrations; this is not a full Supabase migration replay or hosted verification.

Coverage: new/existing exact identity, case-sensitive namesakes, retries, 16 concurrent requests, ambiguous mappings, non-admin membership/revocation, lookup failure, attachment rollback, personal-to-organization attachment, supported Spotify URI and URL forms, unrelated hosts, execute privileges, normalized social persistence, and atomic name-only creation. GitHub Actions runs this suite on each PR.

## Release order and boundary

Preserve the existing `20261008010000_oauth_persistent_connections.sql` migration from main. Apply `20261008020000_onboard_artists_atomically.sql` and `20261008030000_onboarding_membership_lock_privilege.sql`, then `20261008040000_recheck_spotify_social_owner.sql` before deploying the API consumer. It adds service-role-only, security-invoker functions. It does not clean up existing data, add global identity constraints, change canonical mappings, or assign catalog/publishing rights. Existing ambiguous mappings are rejected for review.

Before rollout, verify the target has the existing unique roster-pair constraints, test the function with the service role in an isolated environment, and confirm the API's normal membership authorization. Concurrent requests through this function are serialized; unrelated legacy writers do not acquire this lock and remain part of the broader identity work in recoupable/app#2119.

Hosted acceptance remains: authenticated UI request, API response, persisted organization membership readback, refresh/new-session/workspace switching, and a denied non-admin account. Local fixture success does not establish that the migration has been applied or that production is fixed.

The hosted preview initially rejected `FOR SHARE` because its service role had SELECT but no UPDATE privilege on memberships. The final migration grants UPDATE only on `updated_at`, which is sufficient for row locking. Tests mirror the observed table grants and verify that changing either membership identity is not permitted. No manual dashboard grant is required.

CI pins Ubuntu 24.04 and PostgreSQL 16; local validation also covers PostgreSQL 17. The final migration rejects a social row claimed by a legacy writer between lookup and insertion; a retry resolves the committed owner. It cannot serialize all future writes by unrelated legacy code.

## Manual professional roster

Run `python3 -m unittest discover -s tests -p 'test_professional_roster.py'` for eleven isolated tests covering new/existing records, both roles, explicit confirmation, same-name ambiguity, concurrent retries, revoked access including replay, cross-workspace denial, rollback, client-role denial, and pagination.

Apply migrations `20261008050000` through `20261008050300` before the API and app consumers. This slice requires the existing membership-lock privilege from `20261008030000`. Professional records and request receipts are organization-private with RLS, service-role-only table access, and membership-checked invoker RPCs. The fixture models the hosted service role's BYPASSRLS attribute.

An operator confirmation is a scoped assertion, not globally verified identity. New records create no login account; existing IDs can only be reused inside their organization. Roles create no publishing, royalty, catalog, or company authority. There is no automatic name merge, enrichment, personal-context import, or cross-organization identity linkage. Submitted-name Context intake remains separate.

Replaying the same organization/actor/key and normalized input returns the saved response after a fresh access check. A changed request conflicts. A deliberate new key can create a same-name person after explicit confirmation; the system does not claim names uniquely identify people. No production records are changed by these tests.


Research-to-roster isolation: see [RESEARCH-ROSTER.md](RESEARCH-ROSTER.md) for the
real transaction suite, preserved evidence, explicit enrollment and deployment limits.

## Identity conflict quarantine

Run `python3 -m unittest discover -s tests -p 'test_identity_conflicts.py'` on disposable local
PostgreSQL. It extends the research-roster suite with `20261010211900_context_identity_conflict_quarantine.sql`,
so the inherited research-roster and onboarding regressions also run against the new function. It covers
a Spotify track already mapped to a different ISRC through legacy `song_identifiers`, retry idempotence,
resolution after the legacy mapping is removed, a later observation that confirms the quarantined ISRC,
a reviewed (non-accepted) link that would otherwise block acceptance, an accepted identity link to
another recording, claimed and ready guest completion/adoption, unchanged non-conflicting research and
browser-role denial. On macOS a locale must be exported (for example `LC_ALL=C`) or the postmaster
refuses to start.

Apply the migration before deploying API consumers that read `output.identityConflicts`. A legacy
conflicting mapping is saved as a `conflict` identity link from the track to the existing recording
subject (created if absent), carrying both ISRCs, the provider ID, source URL, retrieval time and
observed title; no private request ID is copied into this shared evidence. An accepted identity link to
another recording is reported through `linkIds` and never downgraded. The request fails with an
`identity_conflict: ` error and `output.identityConflicts`; no songs, identifiers, observed recording,
release or artist subjects, artists or documents are written. A guest workspace still becomes `ready`
(its payload was extracted) while the destination request reports the conflict.

When a later verified observation is accepted for the same track, a conflict link to that recording is
promoted to `accepted` (its evidence kept under `resolvedConflict`) and the track's other open conflict
links become `rejected` with `resolution`, `acceptedIsrc` and `resolvedAt` added to their evidence. A
`candidate` or `rejected` link that still blocks acceptance raises instead of completing without an
accepted identity. Artist-identity ambiguity still rejects transactionally. There is no automatic
merge/split, review operation or cleanup of existing rows; hosted application and live verification
remain outside this fixture.

## Organization-owned player fan contacts

Run `python3 -m unittest discover -s tests -p 'test_player_org_fans.py'` on disposable local PostgreSQL. The suite applies the actual `20261010100000_player_organization_contacts.sql` migration to legacy synthetic fan data and exercises backfill, stable relationship/session IDs, latest non-null contact profiles, parallel sign-ins, separate provider identities despite identical emails, cross-workspace isolation, browser-role denial and existing playback/reporting behavior. CI runs both player suites on PostgreSQL 15 and 16.

Rollout: apply the contact migration before deploying API readers of `contact_id` / `player_fan_contacts`. Existing `connect_player_fan` callers continue working through the new trigger. Artist relationships keep their original IDs; sessions and events are not reassigned. Workspace contacts never merge by email/name or across owners. The migration locks player_fans while backfilling and installing its composite identity FK; new connections can wait briefly during deployment. On API rollback, retain the additive contact schema and trigger so previously deployed capture still maintains contacts. Do not drop the new contacts or remove relationship/session history as a rollback shortcut. Live post-deployment verification is still required.

## Professional artist accounts

Apply `20261023160000_professional_artist_accounts.sql` before deploying the API
and app changes that require `professional.artist_id`. This field references
`accounts.id`, using the existing artist terminology and workflows. New confirmed
professionals use `create_artist_with_roster` in the same transaction as roles and
request receipts. Existing professional IDs keep their linked account. Roster
intent remains explicit; research and name similarity never enroll or merge people.

The migration backfills legacy records and extends saved receipts with the account
link without changing their role snapshots. It contains a guarded, explicitly
confirmed Sidney Swift mapping to the existing artist account; environments
without that professional skip it. Changed prerequisites abort the migration.
Other legacy people receive distinct organization-owned accounts, including when
the original confirmer has left. No catalog, credit or royalty data is assigned.

Run `python3 -m unittest discover -s tests -p 'test_professional_roster.py'`
with PostgreSQL binaries on PATH. The disposable fixture covers real transactions,
parallel retries, rollback of account/profile/roster creation, existing account
reuse, picker-query membership, revoked access, legacy upgrade and old receipt
replay. It does not prove production deployment or authenticated browser behavior.

Roll out in order: database migration, API, app. Keep the additive schema and
linked accounts on app/API rollback; reverting the function to role-only inserts
would violate the required artist link. Production acceptance should read the
saved artist_id, confirm the same ID in GET /api/artists for the organization,
and select it after save and after a fresh page load.

## Catalog measurement reads

Run `python3 -m unittest discover -s tests -p 'test_catalog_measurements.py'` with
PostgreSQL binaries on PATH. `20261230120000_catalog_measurements_latest_per_song.sql`
replaces the bodies of `get_catalog_measurements_aggregate` and
`get_catalog_measurements_page`; signatures, results, owner and grants stay the same.
The suite keeps the original definitions as `old_*` and compares ordered output on
random synthetic histories, checks who can and cannot call each function, and
checks that each function reads one measurement row per song at both 10 and 100 captures.

No API change is needed. To roll back, re-apply the two function definitions from
`20260707120000_catalog_measurements_read_functions.sql` in a new migration.
