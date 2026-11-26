-- Silent-caller hang-up: after idle_prompt_seconds of silence the agent asks "Are you still there?",
-- and after idle_hangup_seconds more it says goodbye and ends the call.
-- Off until switched on. Wording and timings can be changed here without a deploy; the wording of
-- the goodbye is the existing goodbye_message.

insert into public.settings (key, value)
values
  ('idle_hangup_enabled', 'false'::jsonb),
  ('idle_prompt_seconds', '25'::jsonb),
  ('idle_hangup_seconds', '15'::jsonb),
  ('idle_prompt_message', '"Are you still there?"'::jsonb)
on conflict (key) do nothing;
