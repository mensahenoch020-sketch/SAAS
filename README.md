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

## Run the Dwolla Sandbox transfer test

1. In [Dwolla Sandbox Applications](https://dashboard-sandbox.dwolla.com/applications-legacy),
   find the Key and Secret for your Dwolla Balance sandbox app. Confirm your
   Dwolla Sandbox email if you have yet to verify it.
2. In the Relay Wallet service in Railway, add these under **Variables**.

   ```dotenv
   DWOLLA_SANDBOX_KEY=your_dwolla_sandbox_key
   DWOLLA_SANDBOX_SECRET=your_dwolla_sandbox_secret
   DWOLLA_TEST_OPERATOR_EMAIL=your_relay_wallet_sign_in_email
   ```

3. Deploy the changes. Sign in to Relay Wallet using the operator email, open
   **Settings**, and click **Run Dwolla sandbox test**. The test creates two
   synthetic customers, funds the sender with $1.00 from the Dwolla Sandbox
   starter balance, and sends $1.00 from the sender to the recipient.
4. Look for **Status processed** and the Dwolla transfer ID. If the status is
   pending, click **Check transfer status**. Rechecking uses the saved transfer.

The balance test uses Dwolla Sandbox balances exclusively. Relay Wallet's
customer payment screens use the local simulator.

When any of the Dwolla variables above are set, Settings uses Dwolla Sandbox
and disables Sila checks and test actions. You can remove the old `SILA_`
variables from the Relay Wallet service in Railway. Keep `DATA_DIR` and the
existing volume for your Relay Wallet accounts and activity.

### Run the Dwolla Sandbox manual ACH test

1. In **Settings**, wait for the Dwolla balance test to show **Status processed**.
   Under **Manual ACH test**, enter the sample routing and account numbers shown
   there, then click **Link test bank**. This uses the existing test sender and
   accepts the displayed sample details.
2. Click **Verify test bank**. Relay Wallet initiates micro-deposits and verifies
   the bank with sandbox amounts.
3. Click **Start $1 ACH deposit**. If Dwolla shows **pending**, click
   **Process bank transfers** in the [Dwolla Sandbox dashboard](https://dashboard-sandbox.dwolla.com/),
   then return to Relay Wallet and click **Check ACH status**. This dashboard
   action can process other pending sandbox transfers. [Dwolla Sandbox guide](https://developers.dwolla.com/docs/testing#simulate-bank-transfer-processing)
4. After the deposit shows **processed**, click **Start $1 ACH payout**. If the
   payout is pending, repeat the dashboard processing and click **Check ACH status**.
   **Manual ACH test complete** appears once Dwolla reports both transfers as
   **processed**. Keep both transfer IDs for verification.

### Try the customer wallet screens

The Dwolla Sandbox Key and Secret also connect **Overview**, **Add money**,
**Withdraw**, **Send money**, and **Activity**. Each Relay Wallet sign-in has
its own Dwolla Sandbox customer and balance. Click **Activate sandbox wallet**
to create that customer with sample details.

- Under **Add money**, type the displayed sample numbers and link the test
  bank. Click **Verify test bank**, then submit a deposit with an amount.
- Pending ACH transfers are visible in **Activity**. Use **Process Bank
  Transfers** in the Dwolla Sandbox Dashboard and click **Check status** on
  the transaction in Relay Wallet. Once funded, use **Withdraw** to send
  funds back to the linked bank.
- For a wallet-to-wallet transfer, activate a second Relay Wallet account
  and enter its Relay Wallet sign-in email on **Send money**. The shared
  transfer reference appears in both users' Activity views.
- **Activity → View simulator history** opens older local transactions. Use
  the CSV link on the relevant activity screen to export its transactions.

These screens use Dwolla Sandbox and sample data. Live payments and card
funding require separate integrations and provider approval.

## Check the Sila Sandbox connection

Create an app in the Sila Console with **Sandbox** selected. In Railway's
service **Variables**, set `SILA_CLIENT_ID`, `SILA_CLIENT_SECRET`, and
`SILA_APP_HANDLE` to the three matching values from the Sila sandbox app.
Keep `DATA_DIR` and its volume configured. Deploy the changes, sign in, then
open **Settings → Sila Sandbox connection**.

The server requests a test token from Sila's sandbox endpoint and discards
the token after the check. The status is cached per worker until redeploy.
This check does not submit a transfer. Existing Moov variables can be removed.

### Start identity verification in Sandbox

In Sila Console, create and approve a **Priority KYC** sandbox flow. In Railway
set `SILA_KYC_FLOW_UUID` to that flow's UUID and `SILA_TEST_OPERATOR_EMAIL` to
the email of the Relay Wallet account authorized to run test onboarding. Deploy
and sign in as that user. Under **Settings → Sila Sandbox connection**, click
**Register test customer**, then **Start sandbox verification**. The app
supplies a synthetic fixture to Sila. You can manually check verification
status after a few minutes. This step uses Sila Sandbox only and does not link
a bank account, initiate an ACH transfer, or change your simulated balances.

To test with a deliverable contact email, set `SILA_TEST_CONTACT_EMAIL` to a
dedicated mailbox or alias you control. Only the Sandbox registration request
uses this mailbox. The account you sign in with is configured separately by
`SILA_TEST_OPERATOR_EMAIL`.

## Try manual ACH in the local simulator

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
