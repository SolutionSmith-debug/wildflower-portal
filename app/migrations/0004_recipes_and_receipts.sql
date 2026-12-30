-- What the kitchen buys. Amounts are decimal text, so nothing is lost to rounding.
-- priced_on is empty until a person or a receipt has confirmed the price.
CREATE TABLE ingredients (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  pack_cents INTEGER CHECK (pack_cents > 0), pack_amount TEXT NOT NULL DEFAULT '',
  pack_unit TEXT NOT NULL DEFAULT '', cup_grams TEXT NOT NULL DEFAULT '', priced_on TEXT);

CREATE TABLE recipes (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
  flavor_id INTEGER REFERENCES flavors(id), makes_pounds TEXT NOT NULL,
  labor_cents INTEGER NOT NULL DEFAULT 0 CHECK (labor_cents >= 0), note TEXT NOT NULL DEFAULT '');
CREATE TABLE recipe_lines (
  id INTEGER PRIMARY KEY, recipe_id INTEGER NOT NULL REFERENCES recipes(id),
  ingredient_id INTEGER NOT NULL REFERENCES ingredients(id),
  amount TEXT NOT NULL, unit TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE INDEX lines_by_recipe ON recipe_lines(recipe_id);

-- What one bag, its labels and one case box cost, for each size.
CREATE TABLE packaging (
  size_id INTEGER PRIMARY KEY REFERENCES sizes(id), bag_cents INTEGER NOT NULL CHECK (bag_cents >= 0),
  label_cents INTEGER NOT NULL CHECK (label_cents >= 0), box_cents INTEGER NOT NULL CHECK (box_cents >= 0));

-- A receipt is 'new' until a person has checked it. Only then do its prices count.
CREATE TABLE receipts (
  id INTEGER PRIMARY KEY, stored_as TEXT NOT NULL, mime TEXT NOT NULL, fingerprint TEXT NOT NULL UNIQUE,
  shop TEXT NOT NULL DEFAULT '', bought_on TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'new' CHECK (state IN ('new','done')),
  problem TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE receipt_lines (
  id INTEGER PRIMARY KEY, receipt_id INTEGER NOT NULL REFERENCES receipts(id),
  label TEXT NOT NULL DEFAULT '', ingredient TEXT NOT NULL DEFAULT '',
  ingredient_id INTEGER REFERENCES ingredients(id), price TEXT NOT NULL DEFAULT '',
  amount TEXT NOT NULL DEFAULT '', unit TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '');
CREATE INDEX lines_by_receipt ON receipt_lines(receipt_id);
