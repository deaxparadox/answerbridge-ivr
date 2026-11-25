-- Set this to 'elevenlabs' or 'gemini' and the next call makes the live agent send one test credit
-- alert (marked TEST), then clears it. It proves mail gets out of LiveKit's servers without a provider
-- having to run out of credit. Empty means off.
insert into public.settings (key, value, notes)
values ('alert_test', '""'::jsonb, 'Set to elevenlabs or gemini: the next call sends one TEST credit email from the live agent, then clears this')
on conflict (key) do nothing;
