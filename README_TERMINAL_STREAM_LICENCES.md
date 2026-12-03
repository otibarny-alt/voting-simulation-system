# Polling-stream terminal licences

A licence charges a fixed KES 2,600 for Entrance Verification, Voting and ID-to-Serial Lookup for one stream. A station with three streams requires three licences and three STK approvals, for a total of KES 7,800.

## Render setup

Set these environment variables on the voting simulation service.

| Setting | Value |
| --- | --- |
| `TERMINAL_LICENSE_MODE` | `sandbox` for testing, `production` for real charges and credentials |
| `TERMINAL_LICENSE_BASE_URL` | Public HTTPS origin of this service, with no path |
| `DARAJA_CONSUMER_KEY`, `DARAJA_CONSUMER_SECRET` | Daraja app credentials for the selected environment |
| `DARAJA_SHORTCODE`, `DARAJA_PASSKEY` | Lipa Na M-PESA Online configuration for that environment |
| `DARAJA_TRANSACTION_TYPE` | `CustomerPayBillOnline` by default. Use `CustomerBuyGoodsOnline` if provisioned for Buy Goods. |
| `DARAJA_PARTY_B` | Defaults to the business shortcode. Override if required by your merchant configuration. |
| `FLASK_SECRET_KEY` | Use a stable, randomly generated app signing secret of at least 32 characters. Rotating it invalidates outstanding links. |
| Existing SMTP settings | Set the SMTP sender and SMTP host, port and login settings. Delivery uses TLS. |
| Existing voting PostgreSQL settings | The existing shared database must allow creation of the licence table. |

Test with Daraja Sandbox before activating production. Sandbox orders have their own records and only reveal sample credentials. Ensure the public HTTPS callback route accepts traffic from Safaricom.

## Issue one checkout link per stream

1. In Admin Data Files, open the protected Terminal Credentials Lookup and filter to the polling station.
2. Select **Create checkout link** next to the stream. Enter the email address of the official authorized for that stream. Share the generated link with that official.
3. The official enters a Kenyan M-PESA number, approves the KES 2,600 prompt on their phone, and can select **Check payment and email status** while awaiting confirmation. The server verifies the registered checkout ID directly with Daraja. The official receives an email with that reference and a seven-day, one-time credential link.
4. Repeat for each additional stream. Each credential uses its current station/stream assignment in `county_main.csv`. Existing terminal login, entrance pairing and stream opening rules apply. The checkout controls distribution of credentials and does not change the verification service's authentication or administrator exports.

If status remains pending, use the same checkout page to reconcile it. A failed email can also be retried there without another charge. When the page requires review after an ambiguous initiation, use the shown reference (the first ten characters of the order ID, prefixed with TL in Daraja) to reconcile in the merchant account. Only reset a `starting` or `review` order to `ready` in PostgreSQL after verifying that the original request cannot settle. If Daraja accepted it, restore its confirmed checkout ID and set state to `pending` so the app can verify the payment. A spent or expired credentials link can be handled through existing protected administrator distribution after checking the official's identity and payment. Keep station and stream labels and entrance terminal IDs stable while licences are outstanding.
