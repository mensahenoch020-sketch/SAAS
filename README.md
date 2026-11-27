# Relay Wallet

A hosted USD payments simulator with email/password sign-in, isolated workspaces,
manual transaction approval, balances, and an activity log. It supports simulated
debit-card and credit-card funding, ACH debit funding, ACH credit payouts, and
eligible-card payouts. **Use sample details only. No real funds move.**

## Deploy on Railway

1. Sign in to Railway. Choose **New Project → Deploy from GitHub repo** and
   select `mensahenoch020-sketch/SAAS`. Grant Railway access to the repository
   if it does not appear.
2. In the service, add a persistent volume mounted at `/data`. Keep this
   service at one replica. The app stores its SQLite databases on that volume.
3. In **Variables → Raw Editor**, paste `DATA_DIR=/data` and deploy the
   changes. The app generates a session secret on first boot and stores it
   on the volume. Leave `SECRET_KEY` unset for automatic generation. If the
   initial deploy failed before the volume and variable were set, redeploy.
4. Under **Settings → Networking → Public Networking**, click **Generate Domain**.
   Railway uses the Dockerfile and checks the app at `/health`. Open the
   generated HTTPS domain when deployment is healthy.
5. Click **Create account** and use a password of at least 12 characters.
   You can then open your workspace from any browser using that account.

## Check the Moov connection

Create a key in the Moov **test account**. In the Railway service's
**Variables** settings add `MOOV_PUBLIC_KEY` and `MOOV_SECRET_KEY` using the
two values Moov issued. Keep `DATA_DIR` and the volume configured. Deploy
the changes, sign in and open **Settings → Moov connection**.

The app uses a read-only Moov account-list request and shows whether the
credentials were accepted. It does not read or display account records, nor
does it submit a transfer. The check runs on the first Settings visit per
worker and its result stays cached until redeploy. The credential check does
not determine the account's mode, so use only keys from Moov's test account.

## Try manual ACH

1. Open **Add money** and choose **ACH debit funding**. Enter routing number
   `110000000`, account number `000123456789`, and amount `25.00`. Read the
   one-time simulation terms beside the button and click **Add $25.00**.
2. In **Activity**, click **Simulate settlement** when ready to make the test
   funds available.
3. Open **Withdraw** and choose **ACH credit payout**. Use the same sample
   numbers and enter `10.00`. Click **Submit withdrawal**, then **Approve**
   and **Simulate settlement** in Activity. Approving reserves the funds.

**Settings** shows your profile, lets you hide dashboard balances, and lets
you change your password. A password change signs out existing sessions.
Use **Download CSV** in Activity to export your own simulated transactions.

Routing and account number are the only bank-detail fields. The app checks the
routing checksum and keeps only the account's last four digits. A checksum does
not establish account ownership or ACH eligibility.

## Send to another user

Create two sandbox accounts with different emails. Settle a funding transaction
in the sender's workspace. Under **Send money**, enter the registered recipient
email and amount, then click **Send test funds**. The amount immediately moves
from the sender's available balance to the recipient's, and the same transfer
reference appears in both histories. The recipient can then test an ACH payout.
Transfers use simulated funds.

## Run locally on Windows

From PowerShell in the repository folder, with Python 3.12 installed:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:SECRET_KEY = $(py -c "import secrets; print(secrets.token_urlsafe(48))")
$env:DATA_DIR = "data"
$env:COOKIE_SECURE = "0"
.\.venv\Scripts\python.exe -m flask --app app run --port 8765
```

Open http://127.0.0.1:8765 and keep the terminal open. Railway uses HTTPS and
secure cookies by default.

## Scope

Each account owns its workspace and can approve its own simulated transactions.
This release has no live processor, real account validation, independent staff
approval, forgotten-password recovery, email verification, or production abuse controls.
Connecting live money movement requires an approved provider for manual ACH and
card-funded balances and payouts, secure collection, provider-driven settlement
and reversals, and production access and reconciliation controls.
