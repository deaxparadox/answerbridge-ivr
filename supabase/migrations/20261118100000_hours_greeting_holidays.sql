-- Greeting, office hours and closed message, and the US holiday list (client request 2026-11-18).
-- Values only: the settings table is unchanged. Hours are read in the 'timezone' setting
-- (America/New_York), so daylight saving needs no handling here.
update public.settings set value = '"Hello. Thank you for calling Miami Valley Community Action Partnership. This is Brittney. How may I help you?"'::jsonb,
  notes = 'Client''s exact greeting (2026-11-18)' where key = 'greeting';

update public.settings set value = '{"days": "Mon-Fri", "open": "08:00", "close": "17:00"}'::jsonb,
  notes = 'Open from open (inclusive) to close (exclusive), in the timezone setting. Outside these hours, and on any date in holidays, the agent plays closed_message and ends the call' where key = 'office_hours';

update public.settings set value = '"Hours of operation are Monday through Friday, 8:00 a.m. to 5:00 p.m. Offices are closed for holidays. Visiting hours vary by location."'::jsonb,
  notes = 'Spoken by the model only when a caller asks about hours. Keep in step with office_hours' where key = 'office_hours_statement';

insert into public.settings (key, value, notes) values
  ('closed_message', '"Hello. Thank you for calling Miami Valley Community Action Partnership. Currently our office is closed and please call back during working hours."'::jsonb,
   'Client''s exact wording (2026-11-18). Played when the office is closed, then the call ends'),
  ('holidays', '[{"date": "2026-01-01", "name": "New Year''s Day"}, {"date": "2026-01-19", "name": "Martin Luther King Jr. Day"}, {"date": "2026-02-16", "name": "Presidents'' Day"}, {"date": "2026-05-25", "name": "Memorial Day"}, {"date": "2026-06-19", "name": "Juneteenth"}, {"date": "2026-07-03", "name": "Independence Day (observed)"}, {"date": "2026-09-07", "name": "Labor Day"}, {"date": "2026-10-12", "name": "Columbus Day"}, {"date": "2026-11-11", "name": "Veterans Day"}, {"date": "2026-11-26", "name": "Thanksgiving Day"}, {"date": "2026-12-25", "name": "Christmas Day"}, {"date": "2027-01-01", "name": "New Year''s Day"}, {"date": "2027-01-18", "name": "Martin Luther King Jr. Day"}, {"date": "2027-02-15", "name": "Presidents'' Day"}, {"date": "2027-05-31", "name": "Memorial Day"}, {"date": "2027-06-18", "name": "Juneteenth (observed)"}, {"date": "2027-07-05", "name": "Independence Day (observed)"}, {"date": "2027-09-06", "name": "Labor Day"}, {"date": "2027-10-11", "name": "Columbus Day"}, {"date": "2027-11-11", "name": "Veterans Day"}, {"date": "2027-11-25", "name": "Thanksgiving Day"}, {"date": "2027-12-24", "name": "Christmas Day (observed)"}, {"date": "2027-12-31", "name": "New Year''s Day (observed)"}, {"date": "2028-01-17", "name": "Martin Luther King Jr. Day"}, {"date": "2028-02-21", "name": "Presidents'' Day"}, {"date": "2028-05-29", "name": "Memorial Day"}, {"date": "2028-06-19", "name": "Juneteenth"}, {"date": "2028-07-04", "name": "Independence Day"}, {"date": "2028-09-04", "name": "Labor Day"}, {"date": "2028-10-09", "name": "Columbus Day"}, {"date": "2028-11-10", "name": "Veterans Day (observed)"}, {"date": "2028-11-23", "name": "Thanksgiving Day"}, {"date": "2028-12-25", "name": "Christmas Day"}]'::jsonb,
   'Dates the office is closed, as {date, name}. The 11 US federal holidays for 2026-2028 (weekend holidays on the Friday or Monday they are observed). Add MVCAP''s own closure dates here')
on conflict (key) do nothing;
