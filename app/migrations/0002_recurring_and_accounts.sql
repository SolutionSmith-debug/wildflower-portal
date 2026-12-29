-- An invoice waits here until it's sent. Nothing reaches the books or the store before that.
ALTER TABLE invoices ADD COLUMN released_at TEXT;
UPDATE invoices SET released_at = created_at;

-- Orders a store wants again and again
CREATE TABLE recurring (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id),
  location_id INTEGER NOT NULL REFERENCES locations(id), name TEXT NOT NULL,
  every_weeks INTEGER NOT NULL CHECK (every_weeks IN (1,2,4)), next_on TEXT NOT NULL,
  goes_alone INTEGER NOT NULL DEFAULT 0, po_number TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'on' CHECK (status IN ('on','paused','stopped')),
  problem TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX recurring_by_company ON recurring(company_id, status);
-- just_once = 1 is a change to the next delivery only. case_cents is the price the store last saw.
CREATE TABLE recurring_lines (
  recurring_id INTEGER NOT NULL REFERENCES recurring(id), just_once INTEGER NOT NULL DEFAULT 0,
  product_id INTEGER NOT NULL REFERENCES products(id), cases INTEGER NOT NULL CHECK (cases > 0),
  case_cents INTEGER NOT NULL CHECK (case_cents > 0),
  PRIMARY KEY (recurring_id, just_once, product_id));
-- What happened to each delivery. One row each, so none can go twice.
CREATE TABLE recurring_days (
  recurring_id INTEGER NOT NULL REFERENCES recurring(id), deliver_on TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('approved','alone','skipped','missed')),
  order_id INTEGER UNIQUE REFERENCES orders(id), created_at TEXT NOT NULL,
  PRIMARY KEY (recurring_id, deliver_on));

-- Stores asking for an account
CREATE TABLE account_requests (
  id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'new'
    CHECK (status IN ('new','approved','declined')),
  store TEXT NOT NULL, contact TEXT NOT NULL, email TEXT NOT NULL, phone TEXT NOT NULL,
  address TEXT NOT NULL, cert_number TEXT NOT NULL DEFAULT '', cert_year INTEGER,
  message TEXT NOT NULL DEFAULT '', company_id INTEGER REFERENCES companies(id),
  created_at TEXT NOT NULL, handled_at TEXT);
CREATE INDEX account_requests_waiting ON account_requests(status, id);
ALTER TABLE contacts ADD COLUMN phone TEXT NOT NULL DEFAULT '';
