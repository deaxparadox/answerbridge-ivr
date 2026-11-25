-- "Off" for the alert_test setting is an empty value (null), which the agent can test and clear in one
-- atomic update. (The first version stored an empty string, which cannot be compared that way.)
update public.settings set value = null where key = 'alert_test';
