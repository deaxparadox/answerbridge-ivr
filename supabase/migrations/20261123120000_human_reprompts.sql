-- Client call 3 (2026-11-23): do not send callers to a human easily.
-- keyword_reprompt_message: spoken instead of transferring, up to human_reprompt_limit times.
-- directory_reprompt_message: repeated when a staff name is not found, instead of a human transfer.
-- Values only: the settings table is unchanged.
insert into public.settings (key, value, notes) values
  ('keyword_reprompt_message', '"I''m sorry, I didn''t catch that. I can help with many things. Please say a keyword, such as utility assistance."'::jsonb,
   'Client call 3 (2026-11-23): spoken instead of sending the caller to a human, up to human_reprompt_limit times; wording is ours, confirm with the client'),
  ('directory_reprompt_message', '"Please say the staff''s first name and/or last name in order to transfer to the right person."'::jsonb,
   'Client''s exact wording (call 3, 2026-11-23). Repeated, never a human, when a name is not found'),
  ('human_reprompt_limit', '1'::jsonb,
   'How many times a caller who asks for a human or isn''t understood is asked for a keyword before being transferred to the human fallback number')
on conflict (key) do nothing;
