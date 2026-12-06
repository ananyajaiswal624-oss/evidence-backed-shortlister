-- Evidence-Backed Shortlister: database setup.
-- Paste this whole file into Supabase > SQL Editor > New query, then click Run.
-- It is safe to run more than once.

-- One row holding the current job description.
create table if not exists job (
  id int primary key default 1 check (id = 1),
  jd_text text not null default '',
  jd_name text not null default '',
  benchmark_text text not null default '',
  benchmark_name text not null default '',
  req_version int not null default 0
);
insert into job (id) values (1) on conflict (id) do nothing;

-- Requirements extracted from the job description (editable by the recruiter).
create table if not exists requirements (
  id bigint primary key,
  text text not null,
  type text not null check (type in ('must', 'nice')),
  position int not null default 0
);

-- One row per uploaded resume.
create table if not exists candidates (
  id text primary key,
  filename text not null,
  name text,
  date_added text not null,
  added_at double precision not null,
  resume_text text not null default '',
  storage_path text,
  state text not null default 'queued',      -- queued | scoring | done | error | unreadable
  error text not null default '',
  scoring_started double precision,
  status text not null default 'New',        -- New | Sent to manager | Feedback in | Hold | Advance | Reject
  note text not null default '',
  override double precision not null default 0,
  score double precision,
  band text,
  capped boolean not null default false,
  linkedin text not null default '',
  why text not null default '',
  summary text not null default '',
  neutral_facts jsonb not null default '[]'::jsonb,
  results jsonb not null default '{}'::jsonb,
  scored_version int,
  feedback jsonb
);
create index if not exists candidates_added_at_idx on candidates (added_at);

-- Lock the tables: only the server (service role key) can read or write them.
alter table job enable row level security;
alter table requirements enable row level security;
alter table candidates enable row level security;

-- Private storage bucket for the original resume files.
insert into storage.buckets (id, name, public)
values ('resumes', 'resumes', false)
on conflict (id) do nothing;
