# How it's built, and why

Python, FastAPI, SQLite, and pages built on the server. The only JavaScript is `app/static/app.js`, and there's no build step.

| Folder | What's in it |
|---|---|
| `app/services` | The rules: prices, orders, invoices, payments, autopilot. Start here |
| `app/integrations` | QuickBooks, Microsoft 365 and the receipt reader, each with a stand-in for practice and tests |
| `app/web` | Routes. They read the form, call a service and show a page |
| `app/templates`, `app/static` | Pages, styles and icons |
| `app/migrations` | Database tables. Add a new numbered file, and never edit one that has run |

## Rules the code keeps

- **Money is whole cents.** Prices always come from the server. The total in the browser is only a guide.
- **An approval covers exactly what was on screen.** If the order changed in the meantime, it has to be looked at again.
- **One order, one invoice.** The database refuses a second one. Every request to QuickBooks carries an ID made from our own record, so a repeat gives back the first result.
- **QuickBooks decides what's paid.** The portal copies its answer. Coming back from the payment page, or getting a webhook, only makes the portal look sooner.
- **Every email has a unique key.** It's saved before it's sent, so it can't go out twice.
- **A store sees only its own company.** Services check this, not pages. Someone else's record looks the same as one that doesn't exist.
- **The audit log can't be edited.** The database blocks it.
- **An invoice doesn't exist in QuickBooks until it's sent.** The days to pay start then, too. A store never sees one before that.
- **A recurring order needs a yes each time,** from the store, for the exact total on screen. If there's no answer by the cutoff, that delivery doesn't go. A store can turn this off, on a page that says what it means. Even then, a higher price or a missing flavor asks first, and the office's own rules still apply.
- **Asking for an account gives nothing away.** The page answers the same whether or not the address is known, and nobody can sign in until the owner approves.
- **Only the owner approves, sends and records money.** The owner's yes to an account covers its orders, so autopilot approves them. It stops for the owner when shipping has to be added, or when the store is far behind on paying. One switch makes every order wait instead.
- **Recipes and costs stay in the office.** Stores, helpers and the AI assistant can't see them.
- **A receipt changes nothing until a person saves it.** What's read from a photo is a first draft. An older receipt never replaces a newer price.
- **A cost with something missing isn't shown.** The page says what's missing instead. Part-cents are kept until a number is shown.
- **Mistakes after approval** are fixed by canceling, which voids the invoice, and entering the order again.

## Choices worth knowing

- **SQLite** fits one small business on one server, and a backup is one file. Run a single process.
- **Passkeys for the office, emailed links for stores.** Nobody has a password. Opening an emailed link shows a button first, because mail scanners open links and would use it up.
- **Strict page policy.** No inline scripts or styles, so charts are plain SVG.
- **House rules are settings**, not code. The defaults here are placeholders. A business's own rules load from its private folder.
