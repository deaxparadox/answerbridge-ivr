-- Client call 3 (2026-11-23): the goal is that the agent solves the call, so a caller who asks for a
-- human or isn't understood is pushed twice (not once) before a transfer. The first push no longer
-- says "I didn't catch that" (wrong when the caller clearly asked for a human).
-- Values only: the settings table is unchanged.
update public.settings
  set value = '"I can help with many things right here. Please say a keyword, such as utility assistance."'::jsonb,
      notes = 'Client call 3 (2026-11-23): first push when a caller asks for a human or isn''t understood; wording is ours, confirm with the client'
  where key = 'keyword_reprompt_message';

insert into public.settings (key, value, notes) values
  ('keyword_reprompt_message_2', '"I can help with utility assistance, weatherization, rental assistance, housing, food and applications. Please tell me which one you need, or say what you need in a few words."'::jsonb,
   'Second push (see keyword_reprompt_message); wording is ours, confirm with the client')
on conflict (key) do nothing;

update public.settings set value = '2'::jsonb where key = 'human_reprompt_limit';
