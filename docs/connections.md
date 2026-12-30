# Connect QuickBooks and email

## QuickBooks

Start with a sandbox company, which is a free practice copy from Intuit.

### Try it on your own computer

This takes about ten minutes and can't touch a real company.

1. Make an app at [developer.intuit.com](https://developer.intuit.com) with the accounting scope. Under Settings, Redirect URIs, Development, add `http://localhost:8000/office/quickbooks/return`.
2. Run this from the project folder, and paste the two development keys when it asks:

   ```sh
   scripts/try-quickbooks
   ```

   The secret doesn't show while you paste it. The keys stay in `private/`, which git ignores and only you can read. Never put them in a chat, an issue or a commit.
3. In the page that opens, choose Settings, Connected tools, Connect QuickBooks. Pick the sandbox company and confirm its name.

The made-up products are added to the sandbox company, and the check below runs by itself. 

Then try one payment:

1. Choose Orders, then the button for a new order, and pick a made-up store.
2. Open that invoice under Money and press Send invoice. No email leaves your computer.
3. Press See their payment page and pay with one of Intuit's test cards. Never use a real card.
4. Back on the invoice, press Check for a payment. It should say Paid, with one receipt.

If Intuit's practice page won't take the test card, open the invoice in the practice company and choose Receive payment there. Then do step 4. That still tests everything on the portal's side.

To try bringing in stores, choose Stores, Add a store, Bring in stores from QuickBooks. The practice company comes with made-up customers.

### On a server

1. Make an app at [developer.intuit.com](https://developer.intuit.com) with the accounting scope. Add `https://your-address/office/quickbooks/return` as a redirect address. Outside a sandbox, Intuit only accepts `https://`.
2. Put the development keys in `.env`, and set `WF_QBO_ENV=sandbox`.
3. In QuickBooks, give every product a SKU that matches its code in the portal, such as `MAPLE-SMALL`. The portal matches by code and never guesses by name.
4. In the portal, open Settings, Connected tools, Connect QuickBooks. Check the company name it shows, then confirm it.
5. Run the check:

   ```sh
   python -m app.manage check-books
   ```

   It makes an invoice for $12.34, asks for it twice, reads it back, looks for a payment link and voids it.

6. Pay one sandbox invoice from its link, and make sure the portal marks it paid and sends one receipt.

**Look hard at the payment link.** The portal asks for it with `include=invoiceLink`, which needs QuickBooks Payments turned on. If QuickBooks gives no link, the invoice waits under Needs you instead of going out without a Pay button.

**Turn off QuickBooks' own emails** for invoices and payment receipts, or stores may get two of each.

For live use, repeat these steps with production keys and `WF_QBO_ENV=production`. Add `https://your-address/hooks/quickbooks` as a webhook for invoices and payments, and put its verifier token in `WF_QBO_VERIFIER_TOKEN`. Payments then show up in seconds. Without the webhook, the portal checks every ten minutes.

Invoices go out with no sales tax. Make sure that's right for what you sell and where you sell it.

### Bring in your stores

Once QuickBooks is connected, choose Stores, Add a store, Bring in stores from QuickBooks. Pick the wholesale ones, fill in anything that's missing, and add them. The portal only reads the list. It changes nothing in QuickBooks and emails nobody. Each store stays tied to its QuickBooks customer, so its invoices land in the right place.

## Email through Microsoft 365

This needs a mailbox that Microsoft 365 hosts. Using the Outlook app isn't enough, because it opens other mail too. To check, sign in at outlook.office.com with the address. If the mailbox opens, it's the right kind.

1. A Microsoft 365 admin signs in at entra.microsoft.com, registers an app and makes a client secret. Don't give the app `Mail.Send` there, because that would let it send as anyone in the company.
2. The same admin gives it one mailbox, in Exchange Online PowerShell. Both IDs come from the app's page under Enterprise applications.

   ```powershell
   Connect-ExchangeOnline
   Set-Mailbox orders@your-company.example -CustomAttribute1 "portal"
   New-ManagementScope -Name "Portal mailbox" -RecipientRestrictionFilter "CustomAttribute1 -eq 'portal'"
   New-ServicePrincipal -AppId APP-ID -ObjectId OBJECT-ID -DisplayName "Portal"
   New-ManagementRoleAssignment -App APP-ID -Role "Application Mail.Send" -CustomResourceScope "Portal mailbox"
   Test-ServicePrincipalAuthorization -Identity "Portal" -Resource orders@your-company.example
   ```

   The last line should say `InScope` is `True`. Run it for another mailbox too, which should say `False`. It can take up to two hours to work.
3. Fill in the three `WF_GRAPH_` settings and set `WF_MAIL_MODE=graph`.
4. Set the sender under Settings, House rules.

If Microsoft doesn't answer while an email is being sent, the portal won't send it again by itself, because it may have gone out. It asks a person to check Sent mail first.

## Reading receipts

Photos of shop receipts can be read by Claude, Anthropic's AI. Without a key everything still works, and the prices are typed in beside the picture.

1. Make an account and a key at [platform.claude.com](https://platform.claude.com). It's paid by use, so set a monthly limit there.
2. Put the key in `WF_CLAUDE_KEY` on the server. Never put it in a chat, an issue or a commit.
3. Add a receipt under Recipes, Receipts, and check what it read against the picture.

The picture and the list of ingredient names are sent to Anthropic, and nothing else. Hidden details in a photo, such as where it was taken, are removed first. PDFs go as they are.

## AI assistant

It's off until the owner turns it on under Settings, Connected tools. Then add a custom connector in Claude with the address shown there. The owner approves the connection in the portal. Turning it off signs every assistant out at once.
