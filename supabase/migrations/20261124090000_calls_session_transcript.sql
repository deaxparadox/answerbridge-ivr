-- Client call 4 (2026-11-24): one table to review calls. The agent now writes, for every phone call,
-- the LiveKit session ID, the transcript and why the session closed, so a call the client wants to
-- look into (a hang-up, a wrong transfer, dead air) can be read in full, queried and marked as reviewed.
--
--   session_id   LiveKit room session ID (RM_...), the same ID the client sees in Agent Insights. NEW PRIMARY KEY.
--   job_id       the agent job that took the call.
--   close_reason why the agent session ended (participant_disconnected, error, job_shutdown, ...).
--   user_turns   how many times the caller spoke (0 = the caller never said anything).
--   transcript   the conversation with timestamps and tool calls, as JSON.
--   errors       counts of errors during the call (speech recognition, model, voice).
--   reviewed     false until the client marks the call as reviewed. The agent never writes this column.
--   notes        free text for the client's review. The agent never writes this column.
--
-- Existing rows have no session ID, so they get 'legacy-<old id>' (nothing is lost; the old uuid is in it).
-- The old uuid id column is dropped: the client asked for the session ID to be the key, not a generated id.
-- outcome gains 'in_progress' (written when the call starts; a call that never finishes stays that way),
-- 'error' and 'unknown', so 'caller_hung_up' only means the caller really left.

alter table public.calls
  add column session_id   text,
  add column job_id       text,
  add column close_reason text,
  add column user_turns   integer check (user_turns >= 0),
  add column transcript   jsonb,
  add column errors       jsonb,
  add column reviewed     boolean not null default false,
  add column notes        text;

update public.calls set session_id = 'legacy-' || id::text where session_id is null;

alter table public.calls alter column session_id set not null;
-- Safety net while the agent that does not send a session ID is still running: a row written without one gets
-- 'pending-<uuid>' instead of failing and losing the call record. The new agent always sends the real ID.
alter table public.calls alter column session_id set default ('pending-' || gen_random_uuid()::text);
alter table public.calls drop constraint calls_pkey;
alter table public.calls add primary key (session_id);
alter table public.calls drop column id;

alter table public.calls drop constraint calls_outcome_check;
alter table public.calls add constraint calls_outcome_check check (
  outcome in ('transferred', 'escalated', 'ended', 'transfer_failed', 'caller_hung_up',
              'in_progress', 'error', 'unknown')
);

create index calls_unreviewed_idx on public.calls (started_at desc) where not reviewed;

comment on column public.calls.session_id is 'LiveKit room session ID (RM_...), as shown in Agent Insights; legacy rows: legacy-<old uuid>';
comment on column public.calls.outcome is
  'transferred, escalated (to a person), ended (agent hung up), transfer_failed, caller_hung_up (session closed because the caller left), error, unknown, in_progress (call not finished or the end-of-call write is missing)';
comment on column public.calls.close_reason is 'Why the agent session closed: participant_disconnected (caller left), error, job_shutdown, user_initiated, task_completed';
comment on column public.calls.transcript is 'JSON list: {at, role: user|assistant|tool, text, interrupted} and tool calls {at, role: tool, name, args, result}';
comment on column public.calls.reviewed is 'Set by the client when a call has been reviewed; never written by the agent';
