# Universal Finance as a Service (UFaaS)

## Overview
Finance as a Service provides a comprehensive suite of financial service integrations tailored for businesses wanting to offer diverse payment solutions to their customers. This projects supports multiple payment models including one-time payments, wallet-based transactions, subscriptions, metered services with expiry, and pay-as-you-go options.

## Features
- One-Time Payment: Ideal for e-commerce platforms looking to facilitate immediate, single transactions.
- Wallet-Based System: Users can pre-load funds into a digital wallet for seamless microtransactions.
- Subscription Model: Enable recurring billing cycles for services or products on a regular basis.
- Metered Services: Charge users based on usage with an expiration feature for unused services.
- Pay As You Go: Flexible payments based on the usage of services or products in real time.

## Getting Started
### Prerequisites
- Python 3.8 or higher
- API keys (obtained from your UFaaS account)

### Installation
Install the UFaaS SDK using pip:

```bash
pip install ufaas
```
## Configuration
Import and configure the SDK with your API credentials:

```python
from ufaas import ufaas


# Initialize the SDK
faas = ufaas(api_key='your_api_key_here')
```

## Usage
Below are the sample usages for each financial service model:

### One-Time Payment
```python
faas.one_time_payment(amount=100.00, currency='USD', customer_id='cust123')
```

### Wallet-Based Transactions
```python
faas.load_wallet(user_id='user456', amount=150.00)
faas.wallet_transaction(user_id='user456', transaction_amount=20.00)
```

### Subscription
```python
faas.create_subscription(plan_id='plan789', customer_id='cust123')
```

### Metered Service with Expiry
```python
faas.record_usage(user_id='user456', service_id='serv987', usage_amount=5)
faas.set_expiration(user_id='user456', service_id='serv987', expire_after='30 days')
```

### Pay As You Go
```python
faas.pay_as_you_go(user_id='user456', service_used='data', amount_used=10)
```

## Support
For support, please contact our helpdesk at support@ufaas.io or visit our documentation at ufaas.io/docs.

## Contributing
We welcome contributions from the community. If you wish to contribute to the SDK, please review our contribution guidelines and open a pull request.

## License
Distributed under the Apache 2.0 License. See LICENSE for more information.
## Idempotent enrollment creation

`POST /enrollments` accepts an optional `idempotency_key`. A repeated request
with the same key (per tenant) returns the enrollment created by the first one
and applies no side effects again; a key reused for a different owner,
purchase, invoice or bundles is rejected with `409 idempotency_key_conflict`.
Shop sends `shop:<purchase>:<item>` so a retried delivery never grants a
purchase twice. The unique index `tenant_idempotency_key_unique` is partial
(string keys only), so existing enrollments are unaffected; Beanie creates it
at startup.

## Metered sessions

Usage that runs over time (a live dictation, a call) is a *metered session*
(`app/apps/session`). A service opens it, sends heartbeats, and finishes it;
saas decides how it is paid and charges it. Nothing is specific to one asset
or product: limits are tenant configuration.

| Route | Purpose |
|---|---|
| `POST /sessions` | Open. Body: `user_id`, `workspace_id`, `asset`, `variant`, `operation_key` (optional), `fallback` `{asset, unit_price, precheck_units}`, `meta_data`. Answer: `session_id`, `billing`, `units_available`, `cap_units`, `reason`, `lease_seconds`. |
| `POST /sessions/{id}/heartbeat` | `{units_used}`. Renews the 90 s lease (send one every 30 s). A `status` other than `open` means: stop. |
| `POST /sessions/{id}/finish` | `{units_used, idempotency_key}`. Charges the session. Answer: `asset_units_drawn`, `covered_units`, `fallback_units`, `fallback_amount`, `fallback_unpaid`, `usages`, `settled`. Safe to repeat. |
| `GET /sessions/{id}` | Read one session (services and support; needs a scope). |
| `GET /sessions/summary?asset=` | What a user has of the asset, for an app: `units_left`, `expire_at` (when the last enrollment with units ends; null if none or one never ends), `live_sessions`, `max_sessions`. A person reads their own; another user needs a read scope. |
| `GET /operations/{key}/coverage?asset=&user_id=` | What an operation's parts have paid: confirmed `covered_units`, `pending_units`, `fallback_units`. Needs a scope. |
| `POST /usages` with `operation_key`, `operation_asset`, `units`, `idempotency_key` (and `units_amount`) | A usage that is a part of an operation pays only the units not paid yet. The four fields go together (422 otherwise). Fully covered: `200` with `uid: null`, `amount: "0"`; nothing is recorded. Needs a scope. |
| `POST /enrollments/trial` | `{user_id, asset, quota, days}`. One `promotion` enrollment per user and asset for all time (key `trial:<asset>:<user_id>`); a repeat returns the first. |

**Access.** A person may open a session on their own units and drive it
themselves. A session a service opened is driven (heartbeat, finish) only by
that same caller or by a service with a finance scope, never by the user it
runs for: they could end it with 0 units. Reading a session, naming an
`operation_key` (on a session or a usage) and the coverage need a scope: a
person who could name an operation could make its real parts free. The
fallback's `unit_price` must be above 0.

**Billing.** `subscription`: the user has units of the asset (the workspace's
enrollments, then the personal ones, as `create_usage` draws them) and a free
slot; at the end the units are drawn up to what is left and the rest goes to
the fallback asset at the caller's `unit_price`. `fallback` (`reason`
`no_units` or `session_limit`): the fallback asset pays all of it. `refused`:
nothing can pay. Units are never borrowed; the fallback asset follows the
usual borrow rules (coin only). Overdue debt on the fallback asset does not
stop a session the user's own units pay.

**Cap.** When the fallback cannot pay, `cap_units` is the units available
minus what the user's other sessions have reserved; the caller must end the
session there. Under the asset's `min_cap_units` the session is refused.

**Keys.** The usages of a session are recorded under
`session:<id>:asset` and `session:<id>:fallback`, never under the caller's
finish key: a finish key used again cannot return another session's usages.

**Slot lost.** A session without a heartbeat for 90 s loses its slot. When
its next heartbeat finds the slot taken, it takes a free one; when the limit
is full the heartbeat answers `billing: fallback` (`reason: session_limit`)
and the session is paid by the fallback from then on: the units it had
used by then are still drawn from the asset, only the later ones go to the
fallback. If the fallback cannot
pay, `cap_units` is set to the units used, so the caller ends it.

**Borrowing.** `Configuration.borrowable_assets` (default `["coin"]`) names
the assets a postpaid tenant lends; every other asset is paid from what the
user has (402 otherwise) and has no credit headroom.

**Tenant configuration** (`Configuration.metered_assets`, per asset):
`max_sessions` (sessions of one user at the same time; none = no limit),
`min_cap_units`, `max_session_parts` (4), `max_usage_parts` (2). Example:
`{"dictation_seconds": {"max_sessions": 2, "min_cap_units": 5}}`.

**One operation, one charge.** Parts that name the same `operation_key`
(a dictation's live links, which replay the same audio, and its file) cost
what the largest part costs, in units and on the fallback asset together
(`metered_operations`, one record per tenant, user, asset and key, kept
7 days). A charge is reserved in the record before its usage is recorded and
is taken out again when the usage fails, so units nothing paid never count
as paid. An operation takes `max_session_parts`
session parts and `max_usage_parts` other usages; a part above that is
charged on its own in full.

**Never lost, never twice.** The amount is stored on the session (`asked`)
before the usage is recorded; a replay records exactly that amount under the
same idempotency key, whatever is left by then. The scheduler runs
`apps.session.reconciler` every minute (`SESSION_RECONCILER_ENABLED`,
`SESSION_RECONCILER_INTERVAL_SECONDS`): a session without a finish is settled
with its last heartbeat's units when its lease is over; a settle that failed
is tried again (oldest due first, 8 tries, then `status: failed`).

**Logs:** `session.opened`, `session.settled`, `session.settle_failed`,
`session.expired`, `session.reconciled`, `session.reconcile_failed`,
`session.reconcile_gave_up` (error), `session.fallback_unpaid`,
`session.uncovered`, `session.operation_closed`, `session.usage_part`,
`session.paid_twice` (error), `session.finish_repeated`, `session.slot_lost`.

**Known limits.** Units are not refunded by a cancelled fallback usage. While
a draw has no outcome, another usage of the operation pays its full price; if
the replay then confirms the draw, those units are paid in both and
`session.paid_twice` names the user for a manual refund. A session that
reports more units than its cap is charged for them on the fallback (which
may be refused: `session.fallback_unpaid`). The reconciler is off under
tests (`TESTING`, pytest), like the invoice scheduler.
