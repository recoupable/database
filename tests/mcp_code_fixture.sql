-- Synthetic overlap: the same account and release in two different organizations.
-- This is run only inside the disposable test cluster.
create function pg_temp.seed_release(p_actor uuid, p_owner uuid, p_album text)
returns uuid language plpgsql as $$
declare
  v_resource uuid;
  v_subject uuid;
  v_request uuid := gen_random_uuid();
  v_attempt uuid := gen_random_uuid();
  v_source uuid := gen_random_uuid();
  v_version uuid := gen_random_uuid();
  v_result uuid := gen_random_uuid();
  v_url text := 'https://open.spotify.com/album/' || p_album;
begin
  insert into public.context_resources(provider, resource_kind, provider_id, canonical_url)
    values ('spotify', 'release', p_album, v_url)
    on conflict (provider, resource_kind, provider_id) do update set canonical_url = excluded.canonical_url
    returning id into v_resource;
  insert into public.context_subjects(kind, resource_id) values ('release', v_resource)
    on conflict (resource_id) do update set kind = excluded.kind returning id into v_subject;
  insert into public.context_resource_links(resource_id, subject_id, relation, status)
    values (v_resource, v_subject, 'identity', 'accepted') on conflict do nothing;
  insert into public.context_requests(id, owner_id, created_by, resource_id, idempotency_key,
                                      input_fingerprint, input, status, output)
    values (v_request, p_owner, p_actor, v_resource, 'fixture-' || p_album, repeat('a', 64),
      jsonb_build_object('kind','release','releaseId',p_album,'url',v_url), 'partial',
      jsonb_build_object('subjectIds',jsonb_build_array(v_subject)));
  insert into public.context_attempts(id, owner_id, request_id, module, attempt, status, provider,
                                      recipe_version, schema_version)
    values (v_attempt, p_owner, v_request, 'spotify_release_context', 1, 'succeeded', 'spotify', '1', '1');
  insert into public.context_sources(id, owner_id, kind, source_url)
    values (v_source, p_owner, 'provider_metadata', 'https://api.spotify.com/v1/albums/' || p_album);
  insert into public.context_source_versions(id, owner_id, source_id, fingerprint)
    values (v_version, p_owner, v_source, repeat('b', 64));
  insert into public.context_results(id, owner_id, attempt_id, subject_id, topic, reuse_key, status,
                                     evidence_kind, normalized_response, coverage)
    values (v_result, p_owner, v_attempt, v_subject, 'spotify_release_context',
      encode(sha256(convert_to(p_album, 'UTF8')), 'hex'), 'accepted', 'observation',
      jsonb_build_object('releaseId',p_album,'album',jsonb_build_object('id',p_album,'name','Fixture release'),
        'tracks',jsonb_build_array(jsonb_build_object('id',repeat('B',22),'name','First',
          'type','track','disc_number',1,'track_number',1)),
        'trackCoverage',jsonb_build_object('extent','full','collectedSlots',1,'reportedTotal',1)),
      '{"extent":"full"}');
  insert into public.context_result_sources values (p_owner, v_result, v_version);
  insert into public.context_documents(owner_id, subject_id, topic, current_result_id, revision)
    values (p_owner, v_subject, 'spotify_release_context', v_result, 1);
  perform public.save_context_spotify_release_track_slots(p_owner, v_request, v_subject, v_result);
  return v_request;
end $$;

create function pg_temp.seed_workspaces() returns jsonb language plpgsql as $$
declare
  actor uuid := gen_random_uuid();
  coworker uuid := gen_random_uuid();
  outside_actor uuid := gen_random_uuid();
  owner uuid := gen_random_uuid();
  other_owner uuid := gen_random_uuid();
  req uuid;
  second_req uuid;
  other_req uuid;
begin
  insert into public.accounts(id, name) values (actor,'Reviewer'), (coworker,'Member'),
    (outside_actor,'Nonmember'), (owner,'Workspace A'), (other_owner,'Workspace B');
  insert into public.account_organization_ids(account_id, organization_id)
    values (actor,owner), (coworker,owner), (actor,other_owner);
  req := pg_temp.seed_release(actor,owner,repeat('A',22));
  second_req := pg_temp.seed_release(actor,owner,repeat('C',22));
  other_req := pg_temp.seed_release(actor,other_owner,repeat('A',22));
  return jsonb_build_object('actor',actor, 'coworker',coworker, 'outside_actor',outside_actor,
    'owner',owner, 'request',req,
    'fingerprint',public.read_context_release_case(actor,owner,req)->>'fingerprint',
    'second_request',second_req,
    'second_fingerprint',public.read_context_release_case(actor,owner,second_req)->>'fingerprint',
    'other_owner',other_owner, 'other_request',other_req,
    'other_fingerprint',public.read_context_release_case(actor,other_owner,other_req)->>'fingerprint');
end $$;
select pg_temp.seed_workspaces();
