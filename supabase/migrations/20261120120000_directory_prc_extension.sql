-- Directory dated 2026-11-19 (client request 2026-11-20): the PRC and Emergency Services team now
-- share one extension, 198, replacing their individual extensions. Values only; no schema change.
update public.directory set extension = '198', updated_at = now()
where (last_name, first_preferred) in (
  ('Bolen', 'Val'),
  ('Byam', 'Maureen'),
  ('Davis', 'Tiffany'),
  ('Henry', 'Elfreda'),
  ('Howard', 'Rena'),
  ('Murdock', 'April'),
  ('Ramos', 'Susanna'),
  ('Robinson', 'Donna'),
  ('Young', 'MarQuetta')
);
