-- tests/fixtures: an INDEPENDENTLY written schema equivalent to what
-- migration 0116_ci_repair_custody.sql installs -- no comments inside the
-- DDL, different whitespace and keyword case, no IF NOT EXISTS, no
-- transaction wrapper and no ledger row -- so a test can pre-create the
-- custody objects the way an operator might, then prove the runner
-- accepts them as byte/metadata-equivalent and writes only the ledger.
create table ci_repair_custody (
  project_key text not null, custody_id text not null, repository text not null,
  pr_number integer not null, branch text not null, base_branch text not null,
  head_sha text not null, revision integer not null default 1,
  custody_revision integer not null default 1,
  aggregate_pr_number integer not null, aggregate_designation_revision integer not null,
  origin_merge_sha text not null, unresolved_merge_sha text not null,
  lineage_chain_json text not null,
  state text not null check (state in ('accepting', 'finalizing', 'consumed', 'abandoned')),
  founding_review_id text, founding_candidate_sha text, finalized_head_sha text,
  merger_thread_id text not null, merger_generation integer not null,
  intent_state text not null default 'none' check (intent_state in ('none', 'pending', 'pushed')),
  intent_prior_head_sha text, intent_head_sha text, intent_candidate_sha text,
  intent_review_id text, intent_renewed_review_id text, intent_created_at text,
  landed_merge_sha text, landed_combined_head_sha text, landed_relation text,
  consumed_corrective_merge_sha text,
  bound_at text not null, bound_by text not null, updated_at text not null,
  primary key (project_key, pr_number, custody_id)
);
create unique index ci_repair_custody_live_idx on ci_repair_custody (project_key)
  where state in ('accepting', 'finalizing');
create index ci_repair_custody_pr_idx on ci_repair_custody (project_key, pr_number);
