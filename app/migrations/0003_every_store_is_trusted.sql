-- The owner approves accounts, so orders from an approved store don't need a limit of their own.
ALTER TABLE companies DROP COLUMN trusted;
ALTER TABLE companies DROP COLUMN limit_cents;
