-- Natural-sounding replies (2026-11-23): the agent should not feel like a recording, so callers stay.
-- The client's own sentences are untouched. Ours change:
--   keyword_reprompt_lead_ins: a short opener before each repeat of the client's keyword sentence.
--   fallback_message: spoken when a caller is finally handed to a person; less of a refusal.
--   goodbye_message: drafted by us, warmed up.
-- Values only: the settings table is unchanged.
insert into public.settings (key, value, notes) values
  ('keyword_reprompt_lead_ins', '["I understand.", "I''m happy to help.", "Let''s get you to the right place.", "Thanks for bearing with me.", "I want to get this right for you."]'::jsonb,
   'A short opener spoken before each repeat of keyword_reprompt_message, in turn, so repeats do not sound like a recording. Ours, not the client''s; an empty list turns them off')
on conflict (key) do nothing;

update public.settings
  set value = '"I''m sorry I couldn''t get that sorted out for you. Let me get a team member on the line who can help."'::jsonb,
      notes = 'PENDING CLIENT: spoken when escalating to a human. Reworded 2026-11-23 to sound less like a refusal; confirm with the client'
  where key = 'fallback_message';

update public.settings
  set value = '"Thank you so much for calling Miami Valley Community Action Partnership. Take care."'::jsonb,
      notes = 'Drafted by us (the script has none); warmed 2026-11-23. Spoken when the caller is finished. CONFIRM with client.'
  where key = 'goodbye_message';
