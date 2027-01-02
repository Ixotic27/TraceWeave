create function public.traceweave_delete(expected_revision bigint)
returns boolean language plpgsql security definer set search_path = '' as $$
declare
  caller uuid := auth.uid();
  current_revision bigint;
begin
  if caller is null then raise exception 'Authentication required'; end if;
  if expected_revision is null or expected_revision < 0 then
    raise exception 'Invalid workspace revision';
  end if;
  perform pg_catalog.pg_advisory_xact_lock(874219621);
  select revision into current_revision
    from public.traceweave_workspaces where owner_id = caller;
  if coalesce(current_revision, 0) <> expected_revision then
    raise exception using errcode = '40001', message = 'Workspace changed; refresh before retrying';
  end if;
  delete from public.traceweave_workspaces where owner_id = caller;
  return true;
end;
$$;
revoke all on function public.traceweave_delete(bigint) from public, anon;
grant execute on function public.traceweave_delete(bigint) to authenticated;
