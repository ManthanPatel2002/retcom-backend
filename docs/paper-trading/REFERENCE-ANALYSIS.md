# Reference analysis — Neostox paper-trading panel

Explored on 2026-12-05 (logged-in session, "Standard" layout). This is a **feature and flow
reference only**. We copy no code, design assets, text or branding. Retcom screens get their own design.

Neostox shows **"Data delayed by 1 Day"** on the free plan, and **₹5,00,000 virtual money**. It caps
trades per day by plan (the basket dialog says "Your plan only allows N trades per day").

## 1. Layout
- **Top bar:** Trade Panel · Courses · Strategies ▾ (Baskets, Pre-Built Strategies) · Screeners ▾
  (Neo Screener, Options Chain, Options Analyzer, Stocks/Index/Industry/Sector Screener) · Reports ▾
  (Dashboard, Day Wise Summary, Trade History) · Feedback · Simple/Standard layout toggle ·
  user name + virtual money balance.
- **Left panel** (collapsible): index tickers (NIFTY, BANKNIFTY, each with a chart icon), and
  three tabs:
  - **Watchlist:** search "Stocks, F&O and Commodities". Hovering a row shows buy, sell,
    chart and remove.
  - **Options Trader:** "AI based" quick options order. You pick index/equity, expiry,
    investment, Buy/Sell, ATM/OTM/ITM, CALL/PUT, NORMAL/…, and MARKET/LIMIT. It also has a
    "Straddle Rate" selector. (The tab is gated, so I only read its form fields from the page.)
  - **Market Watch:** live movers, filtered by Stocks/Options/Futures and Gainers/Losers. Each
    row has Buy, Sell and Open Chart.
- **Bottom panel** (always visible, can be hidden): tabs **Active Positions**, **Pending
  Orders** and **Day's History**, plus live **P/L (Today)** and **P/L (Active Positions)**.
  - Active Positions settings: sort by date, instrument, investment or quantity. Columns can be
    toggled: Order Type, Qty, Entry Price, Investment, Target, Stop Loss, LTP, Fee/Taxes.
  - Pending Orders: Cancel All. Columns: Order Date, Instrument, Order Type, Qty, Request
    Price, LTP, Bid, Offer, Investment, Target, StopLoss.
  - Day's History: group trades (none, or by trade) and sort. Columns: Order Date,
    Instrument, Order Type, Qty, Entry, Exit, Investment, Target, SL, Fee/Taxes, **Net P/L**.

## 2. Option chain (main screen)
- Controls: Underlying (indices, about 200 F&O stocks, and MCX: COPPER, CRUDEOIL(M), GOLD(M),
  MCXBULLDEX, NATGASMINI, NATURALGAS, SILVER(M), ZINC), Expiry (weekly + monthly + far), and
  Depth (All / nearest 5/10/20/30 strikes).
- Header stats: total call OI and put OI, most active call and put strike, sort by OI or
  volume, **PCR**, last-updated time.
- Each row: CE side (OI, Vol, IV, LTP with % change) · **Strike** · PE side (LTP, IV, Vol, OI).
  Each leg has **B**, **S**, chart and add-to-watchlist buttons. ITM rows are shaded. A
  **Spot** row sits at the ATM point. "High OI" and "High vol" tags appear on cells.

## 3. Order window (modal)
- Title shows the instrument. It displays LTP, change and available **balance**, and has a
  BUY/SELL toggle.
- **Product:** Intraday (MIS) or Overnight (NRML). For equity the panel offers delivery too.
- **Order type:** Market, Limit, **TTL order**, and **Stop limit**. TTL is an auto-limit that
  tracks the price.
- **Target** toggle, as a price or %.
- **Stop loss** toggle: **Fixed** (price or %) or **Trailing** (SL % and "trail by" points).
- **Quantity:** Fixed (shown in lots, with lot size), or **Auto calculate** from an investment amount.
- Summary: quantity × price, and **Margin required** (₹ value) before you submit.
- Modify pending order dialog: change product, order type (Stop Limit "track a trigger
  price", Limit (manual), Track Instrument, Track Parent), tracking price, limit price,
  quantity, target, and stoploss (fixed or trailing). "Margin is recalculated when this
  order executes."

## 4. Strategies
- **Baskets:** create a named basket of orders with notes. Columns: Basket Name, Notes,
  Created On, Total Investment, No. of Times Used, Target, Stoploss, Trigger Info. Each basket
  order counts as one trade toward the daily limit.
- **Pre-Built Strategies:** pick an underlying, an expiry and a **sentiment** (Bullish,
  Bearish, Neutral-Bullish, Neutral-Bearish), then use **"Find Profitable Strategies"**. The
  list includes Bear Call Spread, Bear Put Spread, Long Put, Naked Call, Put Back Spread and
  Short Synthetic, each with a "Read" explainer.
  - Legs table: Buy/Sell, order type (Market/Limit), option, qty, LTP (bid/ask), and **margin
    required per leg**. Shows total margin (with hedge benefit).
  - Payoff summary: **max profit, max loss** (both include fees and taxes), **breakeven(s) at
    expiry**, net credit or debit, and **risk:reward**.
  - Basket-level Target and Stoploss. Execute in **ISO mode** (independent legs) or **COMB
    mode** (combined, all legs as one position).

## 5. Screeners
- **Neo Screener:** cross-segment movers (All, Stocks, Futures, Options, Commodities), with
  "Nifty 50 only" and "Bank Nifty only" filters. Columns: % change vs previous day close,
  % change vs current day open, LTP, volume, bid/ask qty, bid/ask price, spread, parent
  underlying with its % change. Refreshes every few seconds.
- **Options Analyzer:** the top 20 most liquid CE and PE side by side for an underlying and
  expiry. Columns: Bid, Ask, LTP, **Spread**, Volume, bid/ask qty, OI, OI change. Filters for ITM
  and OTM, and sort by volume. Shows the expected "Market Move" in %.
- Stocks, Index, Industry and Sector screeners (gainers/losers by group).

## 6. Charts
- A full-screen modal chart with chart-type (candles, etc.) and timeframe (for example 5m)
  menus, plus Indicators, **Patterns**, **Replay** (bar replay), Go to date, Invert, drawing
  tools (lines, Fibonacci, text, patterns, measure) and an OHLC legend.

## 7. Reports
- **Dashboard:** "Trade Summary – Today" and "Trade Summary – Last 30 days" (margin used,
  running, pending and completed trades, win rate, realized P/L, brokerage, taxes and fees,
  net realized P/L).
- **Day Wise Summary** and **Trade History**: per-day and per-trade P/L with charges.

## 8. User flows observed
1. Option chain → B/S on a strike → order window → product, type, qty, optional target/SL →
   Market Buy → the order shows in Pending Orders or Active Positions → P/L updates live.
2. Watchlist search → add → hover → Buy/Sell/Chart.
3. Pre-built strategy → pick underlying, expiry, sentiment → review legs and payoff → set basket
   target/SL → execute ISO or COMB.
4. Pending order → modify (price, qty, SL type) or cancel (one or all).
5. Reports → dashboard → day-wise → trade history.

## 9. What Retcom adds beyond the reference
- **Real-time** data (SmartAPI), not 1-day delayed, for personal use (see the data-use note in
  SMARTAPI-NOTES.md §10).
- Equity **delivery (CNC)** with holdings, T+1 and corporate actions. Currency (CDS) segment.
- Multiple paper **accounts** (one per strategy deployment, advisor style and manual trading).
- Order types SL-M, GTT (single/OCO), bracket/cover, AMO, IOC.
- Full charges and tax estimates per trade, from the dated rules table.
- A strategy lab: thousands of variants, backtests using the same engine, walk-forward,
  promotion gates, a daily self-improvement loop, and auto-execution of Financial Advisor
  recommendations.
- No daily trade cap. Option Greeks on the chain. Max pain.
