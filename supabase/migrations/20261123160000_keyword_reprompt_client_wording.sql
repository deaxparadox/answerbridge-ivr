-- Client feedback (2026-11-23): "live agent" must not be an answer. A caller who asks for a human or
-- isn't understood hears the same sentence, in the client's exact words, up to 5 times before the
-- human fallback. "Right here" made callers think a machine handles everything.
-- Values only: the settings table is unchanged.
update public.settings
  set value = '"I can help you transfer the call to the correct department. Please say a keyword, such as utility assistance."'::jsonb,
      notes = 'Client''s exact wording (call 3 feedback, 2026-11-23). Spoken every time a caller asks for a human or isn''t understood, up to human_reprompt_limit times; a later push without its own keyword_reprompt_message_N repeats the last one set'
  where key = 'keyword_reprompt_message';

delete from public.settings where key = 'keyword_reprompt_message_2';

update public.settings set value = '5'::jsonb where key = 'human_reprompt_limit';
