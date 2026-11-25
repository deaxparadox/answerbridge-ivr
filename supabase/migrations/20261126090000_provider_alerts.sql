-- One row per paid provider the agent emails about when its credit is used up. The row is what stops
-- every call from sending the same email: the first failure marks it 'depleted' and emails, and the
-- first successful request afterwards sets it back to 'ok'.

create table if not exists public.provider_alerts (
  provider    text primary key check (provider in ('elevenlabs', 'gemini')),
  status      text not null default 'ok' check (status in ('ok', 'depleted')),
  notified_at timestamptz,
  detail      text,
  updated_at  timestamptz not null default now()
);

alter table public.provider_alerts enable row level security;  -- no policies: only the service key reads or writes

insert into public.provider_alerts (provider) values ('elevenlabs'), ('gemini')
on conflict (provider) do nothing;

-- Where the email goes (change it here, no deploy needed).
insert into public.settings (key, value, notes)
values ('alert_email_to', '"anantha@itfrontdesk.com"'::jsonb, 'Email address told when ElevenLabs or Gemini credit is used up')
on conflict (key) do nothing;
