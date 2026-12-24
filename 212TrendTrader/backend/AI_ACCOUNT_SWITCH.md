# AI practice/live account control

The app selects the account for new AI entries. Both accounts retain separate credentials, state directories, SQLite submission journals, holdings and PnL. Switching or pausing entries continues servicing owned positions in both accounts. A switch is requested immediately and acknowledged by the five-minute worker; an in-flight order may finish.

Live starts disabled. The app requires real-money consent, a fresh pinned-account read, validated source hashes and an isolated account without existing positions or orders. Initial funding is at most the previously authorised £100. Extra deposits are excluded until explicitly approved using Change AI budget. Trading returns are reinvestable. Reductions constrain new allocations and adjust the drawdown peak for the funding change; they do not liquidate holdings.

The live execution, lifecycle and portfolio modules are an isolated snapshot of the validated practice implementation, with fixed live origin and runtime paths. They share market research and model signals, never execution state. Future practice strategy fixes must be reviewed and ported explicitly. No demo stop test proves live liquidity or a future fill. Live broker order permissions remain unverified until a real order is attempted; no live order is sent during setup or tests.

Authenticated endpoints: GET/POST /ai/control, GET /ai/accounts/{practice|live}, POST /ai/accounts/{mode}/refresh, POST /ai/funding. GETs do not place orders. Tokens remain server/app configuration, broker secrets remain on the server. Only account-control acknowledgements arm live execution.

Offline validation: python3 -m unittest test_t212_account_switch test_t212_live_portfolio test_t212_live_strategy. Existing practice tests also run before deployment. Mock transports cover lifecycle recovery and order uncertainty; these do not establish profitability.

The live account API setup dialog uses password fields and a secure dialog window, submits over HTTPS without redirects, and retains credentials only in memory until the dialog closes. Server credential replacement uses GET-only verification of the pinned account, holdings, pending orders, order history and metadata; the file is replaced atomically with mode 0600 only after success. This verifies read permissions, not permission to place or cancel orders, and never sends a test order. Failed checks preserve the old key.

The app connection is https://tom212trader.duckdns.org. The independent duckdns_updater.py checks this VM’s public IPv4 address against the hostname every five minutes and updates only that domain when necessary. The DNS credential is private runtime data, excluded from Git and logs. No broker operations are performed by the DNS updater.

Live credential verification, live account refreshes and live execution share a live-account lock. The long-running practice worker uses a separate coordinator lock, so initial live API key setup remains available while practice positions are being managed. Concurrent live account access still blocks credential replacement.
