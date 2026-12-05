# Angel One SmartAPI — notes for Retcom paper trading

Sources: the official docs at https://smartapi.angelbroking.com/docs (pages User, Historical,
WebSocket2, Instruments, RateLimit, MarginCalculator, MarketData, Orders, Option Greeks), read on
2026-12-05, and the official Python SDK https://github.com/angel-one/smartapi-python
(`smartConnect.py`, `smartWebSocketV2.py`).
Markers: **[Docs]** = from the official docs. **[SDK]** = from SDK code only. **[Verify]** = must be checked
live in Phase 1, before code depends on it. SmartAPI changes often, so re-check before every phase.

**Retcom never places real orders.** We use only login, market data, the instrument master,
historical data, margin and the brokerage calculator. We must not call any order, GTT or convert endpoint.
A CI test greps for those paths and fails if any appears.

## 1. Hosts and common headers [Docs]
- REST: `https://apiconnect.angelone.in` (IPv4) or `https://apiconnect-v2.angelone.in` (IPv4/IPv6).
- Headers on every call: `Content-Type`/`Accept: application/json`, `X-UserType: USER`,
  `X-SourceID: WEB`, `X-ClientLocalIP`, `X-ClientPublicIP`, `X-MACAddress`,
  `X-PrivateKey: <api_key>`, and `Authorization: Bearer <jwtToken>` once logged in.
- [SDK] The SDK hard-codes a fake public IP in its `finally` block. **We set these headers
  ourselves** and do not reuse the SDK's header logic.
- Response envelope: `{status, message, errorcode, data}`. Treat it as untrusted and validate
  it with Pydantic (`extra="forbid"` on our side, and tolerate extra keys from Angel with
  `extra="ignore"` only at the adapter edge).

## 2. Auth / session [Docs]
| Call | Path | Body |
|---|---|---|
| Login | `POST /rest/auth/angelbroking/user/v1/loginByPassword` | `clientcode`, `password` (= PIN), `totp`, optional `state` |
| Refresh | `POST /rest/auth/angelbroking/jwt/v1/generateTokens` | `refreshToken` → new `jwtToken`, `refreshToken`, `feedToken` |
| Profile | `GET /rest/secure/angelbroking/user/v1/getProfile` | shows `exchanges` enabled (NSE, BSE, MCX, CDS, NCDEX, NFO) |
| RMS | `GET /rest/secure/angelbroking/user/v1/getRMS` | real account funds (not used for paper) |
| Logout | `POST /rest/secure/angelbroking/user/v1/logout` | `clientcode` |

- **The session is valid until 12 midnight** unless you log out. The docs recommend logging out
  daily.
- TOTP: generated with `pyotp` from the base32 secret shown when TOTP is enabled
  (smartapi.angelbroking.com/enable-totp).
- `.env` keys (you add them): `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE`, `ANGEL_PIN`, `ANGEL_TOTP_SECRET`,
  `ANGEL_CLIENT_LOCAL_IP`, `ANGEL_CLIENT_PUBLIC_IP`, `ANGEL_MAC_ADDRESS`. All are `SecretStr` and never logged.
- Our policy: log in at 08:30 IST. Refresh on HTTP 401/403 or `TokenException`. Fully re-login
  if the refresh fails. Log out at 23:59 IST, after the MCX close. Login is limited to 1 req/s,
  so login attempts have exponential backoff and an alert after 3 failures.
- [Docs] Orders now need a **static-IP-based API key**. This doesn't affect us because we place no orders.

## 3. Instrument master [Docs]
- `GET https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json`
  (an older host is `margincalculator.angelbroking.com`). The docs call it a "gzipped CSV dump", but it is
  served as JSON. It is **generated once a day**. No auth is needed.
- Row: `token, symbol, name, expiry, strike, lotsize, instrumenttype, exch_seg, tick_size`
  (+ `is_cas_enabled`). Example: `{"token":"2885","symbol":"RELIANCE-EQ","strike":"-1.000000",
  "lotsize":"1","exch_seg":"nse_cm","tick_size":"5.000000"}`.
- **[Verify] Scaling:** in the example, `tick_size` "5.000000" for ₹0.05 means paise. Strike is
  believed to be ×100 for NFO options, and may be scaled differently for CDS. Confirm against
  known contracts on the first download and encode it per `exch_seg` in the adapter, with tests.
- Other useful endpoints: `searchScrip` (1 req/s), `nseIntraday`/`bseIntraday` (MIS-allowed scrips
  and their **leverage multiplier**), and `securities/v1/cautionaryScrips` (ASM/GSM/T2T messages).
- Expired contracts **disappear** from the master. We keep every contract we have ever seen
  (soft-retire, never delete).

## 4. WebSocket 2.0 (live ticks) [Docs]
- URL `wss://smartapisocket.angelone.in/smart-stream`. Headers: `Authorization` (jwt),
  `x-api-key`, `x-client-code`, `x-feed-token`. Auth failures return 401 with `x-error-message`.
- **Limits: up to 3 concurrent connections per client code. 1000 token subscriptions per
  session** (token×mode counts. Subscribe one mode per token). We plan for ≤ 3 × 1000 = 3000.
- Heartbeat: send text `ping` every **30 s** (the docs say 30 s; the SDK default is 10 s). Expect `pong`.
- Subscribe: `{"correlationID":"<10 chars>","action":1,"params":{"mode":M,"tokenList":[{"exchangeType":E,"tokens":[...]}]}}`.
  `action 0` = unsubscribe. You can subscribe and unsubscribe on a live connection without reconnecting.
- Modes: 1 = LTP (51-byte packet), 2 = Quote (123 B), 3 = SnapQuote (379 B, with best-5 depth, OI, circuits,
  52-week high/low). [SDK] 4 = Depth-20, **NSE cash only, max 50 tokens**.
- Exchange types: [Docs] 1 nse_cm, 2 nse_fo, 3 bse_cm, 4 bse_fo, 5 mcx_fo. [SDK] 7 ncx_fo,
  **13 cde_fo (currency)**. **[Verify]** that 13 streams CDS for our account.
- Binary, **little-endian**: mode u8 @0, exch u8 @1, token 25 bytes ASCII NUL-terminated @2, seq i64 @27,
  exch_ts_ms i64 @35, LTP @43, last-qty @51, ATP @59, volume @67, total-buy-qty f64 @75,
  total-sell-qty f64 @83, O/H/L/C @91/99/107/115, LTT @123, OI @131, OI-chg% @139 (garbage, ignore),
  best-5 @147 (10 × 20 B: flag i16, qty i64, price i64, orders i16), upper circuit @347,
  lower circuit @355, 52-week high @363, 52-week low @371.
- **Prices are in paise: divide by 100. For currency, divide by 10,000,000** (4 decimals). Convert straight
  to `Decimal`, never float.
- **[Verify]** Best-5 buy/sell flag: the docs say 1 = buy and 0 = sell, while the SDK comment says 0 = buy.
  Decide from the live data, where bid < ask.
- Index feeds have no sequence number. "Packet received time" is a dummy value.
- Errors: E1001 invalid payload, E1002 subscription limit exceeded.
- Reconnect: the SDK only gives basic retry. **We write our own:** exponential backoff (1 → 60 s, jitter),
  re-subscribe from our subscription registry, a gap flag on candles after a reconnect, and a
  staleness alarm if a subscribed liquid token is silent for more than 10 s in market hours.
- A separate order-status WebSocket exists. We don't use it (no real orders).

## 5. Historical candles and OI [Docs]
- `POST /rest/secure/angelbroking/historical/v1/getCandleData`. Body: `exchange`, `symboltoken`,
  `interval`, `fromdate`/`todate` as `"yyyy-MM-dd HH:mm"` (IST). Response rows are
  `[ts_iso_+05:30, o, h, l, c, v]` (float, so convert to Decimal through `str`).
- Exchanges: **NSE, NFO, BSE, BFO, MCX. CDS is not listed**, so there is no currency history through
  SmartAPI **[Verify]**.
- Max days per request:

| Interval | Max days |
|---|---|
| ONE_MINUTE | 30 |
| THREE_MINUTE | 60 |
| FIVE_MINUTE / TEN_MINUTE | 100 |
| FIFTEEN_MINUTE / THIRTY_MINUTE | 200 |
| ONE_HOUR | 400 |
| ONE_DAY | 2000 |

- OI history: `POST .../historical/v1/getOIData`. It works **"for live F&O contracts"** only. Rows are `{time, oi}`.
- **Expired contracts:** there is no documented way to get them. Tokens leave the master after expiry.
  **[Verify]** whether candles for an expired token still return. Plan for "no": **we record our own
  F&O history from day 1** (1-minute candles + OI for every contract we subscribe to, and an EOD pull for all
  near-ATM contracts before they expire).
- How far back the data goes: not documented. **[Verify]** by probing (we expect several years
  for equities on daily candles).

## 6. Rate limits [Docs] — per client code. Exceeding them returns **403 "Access denied"**.
| Endpoint | /s | /min | /hr |
|---|---|---|---|
| loginByPassword | 1 | – | – |
| generateTokens | 1 | – | 1000 |
| getProfile | 3 | – | 1000 |
| **getCandleData** | **2** | **40** | **2000** |
| market/v1/quote | 10 | 500 | 5000 (the Market Data page says "1 req/s, 50 tokens") → **we use 1/s** |
| getLtpData | 10 | 500 | 5000 |
| margin/v1/batch | 10 | 500 | 5000 |
| marketData/v1/optionGreek | 1 | – | – |
| searchScrip | 1 | – | – |
| (orders 9/s combined) | | | — not used |

- Our limiter: a token bucket for each endpoint with **all three windows**, shared by every process
  through Redis. 403 and 429 get backoff with jitter. Historical backfill runs at a ≤ 1.5/s, ≤ 35/min,
  ≤ 1800/hr budget, which leaves headroom.
- Backfill cost example: NIFTY 500 at 1-minute for 1 year = 500 × ~13 requests = 6,500 calls, about
  3.7 hours at 1800/hr. Daily top-up (1 request per instrument per interval) takes minutes.

## 7. Live quote API (REST snapshot) [Docs]
- `POST /rest/secure/angelbroking/market/v1/quote/` with `mode` LTP | OHLC | FULL and
  `exchangeTokens {"NSE":[...],"NFO":[...]}`. **Up to 50 tokens per request. All exchanges**
  (NSE, NFO, BSE, MCX, CDS, NCDEX).
- FULL gives LTP, OHLC, last qty, feed and trade time, ATP, volume, OI, circuits, total buy and sell qty,
  52-week high/low, and best-5 depth. Prices come in rupees (floats).
- We use it for: the opening snapshot, option-chain rows that aren't subscribed (≤ 50 tokens per second),
  and filling gaps after a WebSocket reconnect.

## 8. Margin calculator [Docs]
- `POST /rest/secure/angelbroking/margin/v1/batch`, 10 req/s, **≤ 50 positions per request**.
- Position fields: `exchange` (NSE, BSE, NFO, BFO, MCX: **no CDS**), `qty` (for NFO it is units, check
  [Verify]), `price`, `productType` (DELIVERY, CARRYFORWARD, MARGIN, INTRADAY, BO), `token`,
  `tradeType` BUY/SELL, `orderType` LIMIT/MARKET/STOPLOSS_LIMIT/STOPLOSS_MARKET.
- Response: `totalMarginRequired` and `marginComponents{netPremium, spanMargin, marginBenefit,
  deliveryMargin, nonNFOMargin, totOptionsPremium}`. It understands hedge benefit for baskets.
- We use it to **calibrate** our own margin model once a day, and as an on-demand "broker margin" value
  shown in the order window. See ARCHITECTURE §5.4.

## 9. Option Greeks, gainers/losers, PCR, OI build-up [Docs + SDK]
- `POST .../marketData/v1/optionGreek` (underlying + expiry, then delta, gamma, theta, vega and IV for
  the whole chain). **NSE only. 1 req/s.** We compute our own Greeks (Black-76/BS, from
  `knowledge/14-derivatives/option-pricing-models.md`) for every segment, and use Angel's for cross-checks.
- `gainersLosers`, `putCallRatio`, `OIBuildup` (SDK paths under `marketData/v1/`): optional inputs
  for the Market Watch screen. Their parameters need **[Verify]**.
- A brokerage calculator API exists (Docs menu). We may use it to cross-check our charges
  engine. **[Verify]** the fields.

## 10. Constraints and risks for Retcom
1. **Currency (CDS):** there are live quotes (quote API, and probably WebSocket type 13), but **no historical
   candles and no margin API**. Currency backtests can only use data we record ourselves from day 1.
   Currency margin comes from our own model only.
2. **No expired-contract history**, so option backtests over past years have no real option
   prices. Options: (a) record from now on, (b) a clearly labelled *synthetic* option-price
   backtest (BS/Black-76 from the underlying + India VIX or IV), kept apart from real-price
   results, and (c) buy a historical F&O dataset later (it costs money, so that's your call).
3. **3000 live tokens maximum** (3 connections × 1000). We need a priority subscription manager (ARCHITECTURE §4.3).
4. **Data-use terms:** the ChatGPT reference points to SEBI's May 2024 norms and the NSE policy that limits using
   real-time exchange data in third-party virtual-trading platforms. Using your own Angel One API
   key for **personal** paper trading is the current phase (see the memory note "personal-use
   phase"). **Before Retcom serves other users,** a licensed data feed or delayed data and a legal review are
   required. The design keeps the data source pluggable for this reason.
5. **One client code for everything:** every rate limit is per client code. Backfill, live data
   and the margin checks all share one budget, so we use a central limiter.
