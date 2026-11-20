-- Transfer numbers (client request 2026-11-19). Values only: the settings table is unchanged.
-- human_fallback_number: third-party answering service, rung when the AI can't help or a transfer fails.
-- pbx_main_number: MVCAP office; extension transfers dial it, pause, then send the extension.
-- transfer_override_number: cleared so transfers go to their real targets.
update public.settings set value = '"+19012456492"'::jsonb,
  notes = 'Third-party human answering service (client, 2026-11-19). Rung when the AI can''t help and when a transfer fails'
  where key = 'human_fallback_number';

update public.settings set value = '"+19373415000"'::jsonb,
  notes = 'MVCAP office (client, 2026-11-19). Extension transfers dial this number, wait pbx_dtmf_pause_seconds, then send the extension as keypad tones'
  where key = 'pbx_main_number';

update public.settings set value = null where key = 'transfer_override_number';
