-- Cached audio for the fixed lines the agent says (ElevenLabs credit saving), and per-call counts of
-- how many characters were played from the cache and how many were synthesized.

insert into storage.buckets (id, name, public)
values ('tts-cache', 'tts-cache', false)
on conflict (id) do nothing;

alter table public.calls
  add column if not exists tts_chars_cached integer,
  add column if not exists tts_chars_live integer;

comment on column public.calls.tts_chars_cached is 'Characters the agent said from stored audio (no ElevenLabs credits).';
comment on column public.calls.tts_chars_live is 'Characters the agent said that were synthesized live (credits spent).';

-- The cache is switched off until the client turns it on.
insert into public.settings (key, value)
values ('tts_cache_enabled', 'false'::jsonb)
on conflict (key) do nothing;
