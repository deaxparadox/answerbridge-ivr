-- Spoken forms that speech recognition writes for LIHEAP and PIPP ("Lie Heap", "Pip"), so a
-- caller who says them still reaches Utility Assistance. Values only; no schema change.
insert into public.keywords (keyword, alias_of, action, message_source, voicemail_note) values
  ('Lie Heap', 'Utility Assistance', 'alias', 'script', false),
  ('Lye Heap', 'Utility Assistance', 'alias', 'script', false),
  ('Lie Heep', 'Utility Assistance', 'alias', 'script', false),
  ('Pip', 'Utility Assistance', 'alias', 'script', false),
  ('Pippa', 'Utility Assistance', 'alias', 'script', false)
on conflict do nothing;
