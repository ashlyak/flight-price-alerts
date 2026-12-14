# Flight price drop alerts

Checks Google Flights 4 times a day (6 AM, 12 PM, 6 PM, 12 AM IST) for the routes in `routes.json`
and emails you when a round-trip fare is 25% or more below its baseline (recorded 14 Dec 2026).

- Edit `routes.json` to change routes, dates, passengers, stops or baselines.
- Month windows are sampled at ~4 departure dates per month, `default_nights` (6) long unless a route sets `nights`.
- You get one email per new low; if a fare rises back above the threshold, the next drop alerts again.
- If every lookup fails (for example Google changed its page), you get a warning email.

Setup: add repository secrets `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` (a Gmail app password),
then run the workflow once from the Actions tab ("Run workflow").
