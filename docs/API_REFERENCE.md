# API Reference (V52)

Date: 2026-02-22

This document captures the current VNIBB v1 API surface used by the web app and operations workflows.

Base URL:
- Local: `http://localhost:8000/api/v1`
- Production (current OCI deployment): `https://<oci-public-ip>.sslip.io/api/v1`

## Conventions

- Response envelope (most endpoints):
  - `{"error": boolean, "code"?: string, "message"?: string, "data"?: any, "cached"?: boolean}`
- Standard symbol params are uppercase ticker strings (example: `VNM`, `FPT`, `VCB`).
- Timeout behavior:
  - API middleware defaults to a 30s request timeout for non-health routes.
  - Timeout responses return `504` with `code=REQUEST_TIMEOUT`.

## Endpoint Groups

The v1 router mounts the following endpoint groups:
- `/comparison`, `/sectors`, `/equity`, `/screener`, `/financials`, `/dashboard`, `/user`, `/data`
- `/stream`, `/analysis`, `/market`, `/news`, `/listing`, `/trading`, `/derivatives`
- `/copilot`, `/rs`, `/admin`, `/chart-data`
- `/apps-script`: read-only flat-JSON endpoints for Google Apps Script / Sheets consumption; require an `X-API-Key` header matching `VNIBB_APPS_SCRIPT_KEY`.
- Additional aliases: `/compare` (analysis alias), market-news alias routes under `/market`, websocket and export routes mounted without an extra prefix.

## Frontend-Consumed Endpoints (Current)

These are the paths used by `apps/web/src/lib/api.ts`.

### Equity
- `GET /equity/historical`
- `GET /equity/{symbol}/quote`

- `GET /equity/{symbol}/profile`
- `GET /equity/{symbol}/news`
- `GET /equity/{symbol}/events`
- `GET /equity/{symbol}/shareholders`
- `GET /equity/{symbol}/officers`
- `GET /equity/{symbol}/intraday`
- `GET /equity/{symbol}/foreign-trading`
- `GET /equity/{symbol}/subsidiaries`
- `GET /equity/{symbol}/ratios`
- `GET /equity/{symbol}/ratios/history`
- `GET /equity/{symbol}/metrics/history`
- `GET /equity/{symbol}/income-statement`
- `GET /equity/{symbol}/balance-sheet`
- `GET /equity/{symbol}/cash-flow`
- `GET /equity/{symbol}/financials`
- `GET /equity/{symbol}/dividends`
- `GET /equity/{symbol}/trading-stats`
- `GET /equity/{symbol}/ownership`
- `GET /equity/{symbol}/rating`
- `GET /equity/{symbol}/orderbook`
- `GET /equity/{symbol}/price-depth` (alias of `/orderbook`)
- `GET /equity/{symbol}/peers` (V50)
- `GET /equity/{symbol}/ttm` (V50)
- `GET /equity/{symbol}/growth` (V50)

Intraday tape, depth, and `GET /microstructure/{symbol}` responses separate exchange session evidence (`meta.market_session`) from the result of the feed read (`meta.feed`). A timeout or unavailable feed may return HTTP 200 with an `error` and retained observations. Keep those observations and disclose the failure. `source_as_of` dates the observation, `snapshot_at` dates a retained snapshot, and `fetched_at` dates the read; none implies the others. Without independent session evidence, the state is `unknown`.

A successful empty read is not proof of zero trades. A `covered_window` identifies the date and basis of a supported zero; a `vietcap_board` zero is limited to the board record and does not establish odd-lot or put-through activity. For mixed microstructure responses, `meta.input_errors` identifies unsuccessful inputs (`trade_ticks`, `price_depth`, `daily_prices`) independently of the other series and the top-level error.

For microstructure, `meta.trade_as_of_basis` qualifies the trade clock: `admitted_trade_time` for an accepted print, `completed_tick_session` for an exact session receipt, or `null` if neither is known. The trade clock does not date the depth profile, and neither a recent fetch nor a retained print establishes a live feed.

Operational Vietnamese provider requests use Vietcap IQ as the primary source and free VCI as the only secondary provider. Frontend source query options and settings accept `VCI` only; browser-saved selections from retired providers are replaced with `VCI`, while historical response source labels remain unchanged. An HTTP 200 financial-ratios fallback may include usable `data` alongside `error`; consumers retain the table, disclose that warning, and mark the served data as a fallback rather than normal success.

Historical prices merge admitted SQL rows with Mongo/cache rows before requesting upstream gaps. Events and dividends serve available persisted rows before provider requests. Ratio history reads existing certified fiscal Mongo/SQL rows with the same period mapping and per-cell unit admission as financial ratios. These provider fallbacks have a maximum ten-second deadline (or the shorter configured request budget); unavailable ratio history returns an `error`, not a fabricated empty success. Endpoint-owned read-only SQL transactions are released before slow upstream requests; caller-owned transactions are not rolled back.

`GET /equity/historical` separates `meta.excluded_row_count` (unit-rejected source candidates), `meta.excluded_dates` (distinct rejected candidate dates), and `meta.replaced_excluded_dates` (dates with usable same-date replacements). `meta.unresolved_excluded_dates` and `meta.unresolved_session_count` count only dates on the verified exchange calendar without a replacement; rejected closure dates remain in the candidate audit, not in missing-session counts. On calendar-verified daily ranges, `meta.expected_session_dates` is the ordered exchange-session clock. Missing counts separate leading, interior and trailing coverage where observations bound the range. Session counts and dates are null without calendar/interval proof.

Unit-rejection evidence survives numeric conversion of dated provider candidates. A matching SQL row and its recent Redis mirror count as one source observation; distinct same-date candidates can still count separately.

`meta.session_basis` is independent of units: requesting raw does not prove an unadjusted series. A mix of adjusted and unverified rows is not a common basis, and retained action dates can prevent certification even when per-row adjustment flags are true. Index points are served without price rescaling. ATR requires consecutive, source-adjusted equity bars or unscaled index points; it states the observed range and rank sample separately from the request and fetch. Share sizing also requires a positive stop distance and evidence that the final adjusted close still equals its original trading price.
Provider deadlines do not stop already-running synchronous VNStock calls. Identical quote/history/event/dividend acquisitions retain and share their executor future until actual completion, with at most 32 occupied acquisition keys; completed entries are removed. HTTP quote waits remain bounded by the request/provider deadlines. Price-socket quote jobs wait for the shared worker's actual completion, keeping their `websocket_fetch_concurrency` slot even after `vnstock_timeout` expires; admitted late results retain their provider observation timestamp, VND unit and `vnstock:VCI:quote.history` source and are broadcast without another acquisition. Cancellation propagates without cancelling the shared worker. Ratio acquisitions reuse the existing single-worker financial executor, sharing identical keys and rejecting different work while occupied.

**Dividend history** (`GET /equity/{symbol}/dividends`, `limit` 1–200, default 50):

- `data` contains admitted retained observations from `dividends` and `company_events`. An event needs verified source identity, lifecycle status, fiscal entitlement, at least one typed action date and explicit units (`VND/share` cash or percent of existing shares for stock). The latest verified revision governs; unsupported or conflicting observations are not treated as payouts. Legacy typed records are labeled retained observations, not verified payments.
- `meta.coverage` reports `partial` or `unavailable`, the latest admitted action date **and its type**, admitted and discrepancy counts before the row cap, and up to 20 dated discrepancy reasons. Publication/event, ex-rights, record and payment dates remain distinct. Action dates do not establish freshness or prove receipt. `error` distinguishes a failed store read from a successful read with no qualified terms.
- `annual_dps` and `dividend_yield` are `null`: no payout window is certified. Yield would be cash DPS for a defined window divided by a reference price with a known observation date and share basis. No latest-price or lossy provider fallback is used.
- `/events` and `/calendar` advertise `meta.dividend_scope=unreconciled_observations`. `/fundamental-analysis` keeps `data.events` as an array and publishes the same scope and dividend history link under `meta.events`. These raw event values do not substitute for dividend history.

Financial statement units and fiscal basis:
- `/equity/{symbol}/financials` first reads verified IQ records. An empty or unavailable IQ corpus triggers symbol-scoped public IQ acquisition of financial rows and matching descriptors before free VCI supplementation; it does not backfill the market. Verified groups are persisted through the existing structured SQL bridge and remain usable if another dataset fails. Unknown monetary units remain null; descriptor-confirmed VND/share EPS may still be returned. Partial acquisition or persistence is disclosed in `error`, and degraded responses are not cached. Cancellation propagates to the caller; an already-running blocking provider request may finish in its worker thread.
- IQ income `eps` and `eps_diluted` accept the exact descriptor titles `EPS basic (VND)` and `EPS diluted (VND)` as per-share evidence (`VND/share`). These values, including zero, are not monetary totals and are not multiplied by statement amount scales. Explicit unknown/conflicting units or scales still withhold the affected EPS field; unsupported monetary totals remain null. Scoped descriptors, raw values, fiscal identity and field-level unit evidence survive SQL and MCP serving.
- The legacy `/equity/{symbol}/income-statement` applies final EPS admission after ratio enrichment. Ratio EPS is filled only from decoded source evidence with matching fiscal period and consolidation basis; quarterly data must also match flow basis. Missing or conflicting lineage remains unavailable rather than inheriting another quarter.
- Profile, screener and comparison market-cap responses expose `market_cap_provenance` with raw observations and admission status. Unverified units, dates or share bases are withheld; incompatible certified observations are conflicts. Consumers must not infer market-cap units from magnitude or reconstruct a value from undated shares.
- Retained legacy KBS financial rows already convert the provider's `unit=1000` response into VND; VNIBB does not scale them twice. KBS is not an execution source or fallback, so this applies only to already-retained rows, not unmarked sponsor/VCI records. Original values, labels, report `Head`, source dates, consolidation and normalization remain in the retained lineage.
- Unknown unit or conflicting observations produce null monetary fields and an explicit `unavailable_reason`; missing data is not zero. Persisted canonical values are read from `raw_data._financial_lineage`, not guessed from raw field magnitudes. Legacy annual values retain an unconfirmed-basis disclosure.
- A stored financial row is served from `raw_data._financial_lineage.canonical_data` only while the lineage still describes every stored column. A metric the canonical states—null or a different number—is withheld with `unavailable_reason: stored_statement_disagrees_with_lineage`; a metric the canonical omits entirely says nothing and stays served. Every non-null spelling of an aliased metric must agree with each other and the column, or all are withheld. The withheld value is kept in `raw_observation` (MCP) or `raw_data.withheld_observations` (REST), never relabeled under provenance it does not carry. The REST fallback and the MCP admission resolve a semantic alias (`profit_before_tax` for `pre_tax_profit`) before comparing, so both surfaces make the same decision. The sync writes a canonical that matches the row the upsert keeps, and enrichment will not refill or derive from a withheld metric. VCI long/wide rows without header or frame evidence serve no `consolidation_basis` or `flow_basis` rather than an assumed default.
- Accepted wide-row aliases pass through the same unit normalization as mapped metrics, retain selected-field lineage, and follow deterministic field precedence. Unit rejection cannot fall through to a lower-priority alias.
- TTM balance sheets use the latest confirmed quarterly snapshot, not a sum. Income/cash flows require four consecutive quarters with matching units and consolidation. Explicit cumulative-YTD observations are differenced against the preceding quarter; unsupported EPS/share aggregation is unavailable. Incomplete or ambiguous TTM returns a null-valued row explaining the cause.
- Final statement admission checks original fiscal evidence after fallbacks, merges and cache reads. A bare year with an explicit compatible quarter remains valid; ambiguous or contradictory quarters are unavailable. Derived TTM balance snapshots retain and revalidate their original quarterly source proof before relabeling.
- True interest expense requires field-level evidence distinct from total financial expenses. Compatible YTD/TTM flows retain component evidence, including genuine zero; incompatible fallback units or consolidation cannot erase a valid primary observation. Retained raw records are not rewritten by serving admission.
- `/equity/{symbol}/ratios?period=TTM` returns an empty `data` array and an explicit unsupported-period error. Quarterly EPS/DPS are not summed and inherited ratios are not relabelled as TTM; use FY or Q.
- `/growth` uses `((current - previous) / abs(previous)) * 100`, with negative-base and sign-transition metadata separate. Zero/missing prior values are unavailable. Annual income statements and growth retain the same persisted earnings source; the historical `qoq` field compares the same quarter of the preceding year, not adjacent quarters. This is not a new convention for unrelated screener/Matrix metrics.
- Statement payloads retain provider report `Head` and raw values once per statement in source reports, rather than repeating the entire report for every metric/row. Compact serialization does not certify otherwise unknown units or basis.
- Comparison percentage values are not rescaled by magnitude. The stored `raw_data` keys `ocf_sales` and `fcf_yield` are explicitly fraction-valued in the local ratio writer and convert to percent once at that boundary. Loaded-peer means are not the API's industry-wide `sector_averages` cohort.

Quote responses distinguish unavailable data from zero-valued prices. An invalid symbol or a provider failure without a stored quote returns `data: null` with an error; a stored fallback retains its market timestamp and reports the live-source failure. Consumers must not turn `null` into a fabricated zero trade.

HTTP quote metadata separates serving provenance from raw upstream evidence:
- `meta.source` identifies the selected serving path: `redis:price_snapshot`, `postgres:stored_quote`, `mongo:market_prices_eod`, or `vnstock:quote.history`. It does not certify the original supplier.
- Optional `data.upstream_source` and `meta.upstream_source` retain supplied raw source lineage, or `null` when unknown. Storage or transport names do not fill missing supplier evidence.
- Optional `data.as_of` and `meta.as_of` retain the admitted observation clock. `meta.as_of` is an ISO timestamp with timezone, or `null`; a date-only settled observation is represented at midnight in `Asia/Ho_Chi_Minh`, not as intraday precision. Receipt, fetch and write clocks never fill an unknown observation clock; existing `data.updated_at` remains separate.
- `meta.stale` is computed from that admitted clock when constructing the response: age greater than 60 seconds is `true`; an unknown clock produces `null`, not a fabricated fresh or stale status.
- `refresh=true` requests bounded provider acquisition. An unavailable price/unit or acquisition failure may return an admitted stored quote with a nonempty `error`; usable values and the failure disclosure coexist. Error-bearing responses bypass successful-response caching rather than clearing the error to gain cacheability.

WebSocket quote `source` identifies delivery provenance, not independently certified upstream lineage. Watchlist distinguishes HTTP quote, WebSocket and mixed delivery, preserves HTTP refresh warnings alongside usable observations, and labels missing supplier evidence as unknown. A connected socket alone does not establish fresh data or successful provider acquisition.

Pre-review integration limitation: source `37745d91f29face8393af0a16ce2d28faf613d5e` still substitutes the screener materialization partition when an actual `trade_date` is absent. Independent Spec review identified this as a blocker: that partition must not populate `as_of` or `stale`. The contract above is not a claim that this source has passed final review; resolution and exact-source evidence are recorded in `backend-reliability-20261023.md`.

Quote and historical rows expose `price_unit`: `VND`, `index_points`, or
`unknown`. Confirmed equity OHLC, price, previous/raw/adjusted close and absolute
change use VND; percentage change, volume and trading value are not rescaled.
Explicit source unit markers take precedence. Retained legacy
`vnstock_history:KBS`, `vnstock_history:VCI` and `vnstock_history:TCBS` equity
lineage converts thousand-VND once; already-VND values and legitimate low-VND
prices are preserved. New SDK 5 history uses `vnstock5_history:<source>` and
has no established implicit price-unit contract: unmarked values stay unchanged
and `unknown`, including indices, until explicit unit evidence is supplied.
Explicit `VND`, `THOUSAND_VND` and `index_points` markers remain supported.

Unmarked SDK 5 and sponsor/premium records and generic legacy PostgreSQL/Redis
values are not certified by their numeric magnitude. Canonical history excludes
incompatible or unconfirmed rows and discloses excluded rows/partial coverage in `meta.warnings`.
`meta.unit_status` describes selected returned rows, not only the Mongo source.
This can reduce legacy coverage until trusted acquisition fills it; no automatic
production data rewrite is part of this contract. Endpoint cache namespaces are
versioned so old unitless full-response caches cannot bypass the cutover.

Adjustment mode remains independent of currency units. Chart consumers splice
quotes only when units are explicitly compatible and the quote is not older;
raw quotes cannot overwrite same-day adjusted history. MCP raw-row tools retain
unit provenance and disclose unknown-unit comparability instead of implying API
history certification.

Quant daily-return analysis retains dates excluded for unknown/incompatible units.
It tries trusted cache/provider replacements even when the last stored session is
current. If those known excluded sessions remain unresolved, estimators report
insufficient data rather than treating a multi-session move as a daily return.
Weekends and other unobserved calendar dates do not create artificial gaps.
Direct peer momentum and relative rotation omit unresolved price windows;
correlation suppresses returns touching excluded sessions without forward-filling
their closes. Snapshot daily changes use a matching previous settled session or
the snapshot's supported change pair, never an unrelated earlier close.
Backtest and sweep expose their settled-session replay basis: source, dates, adjustment, strategy windows, capital, fees, next-session-open execution and daily zero-risk-free Sharpe convention. Comparable parameters can be replayed; the basis metadata does not establish the cause of a historical deployed discrepancy.


Screener performance enrichment retains original session positions. A lookback
crossing an unresolved unit returns an unavailable metric and clears unsupported
cached values when price history is loaded. Fully populated rows retain the
existing no-query fast path; this is not a historical cache rewrite.

Read-only contract smoke (no authentication, writes or security exceptions):
`python scripts/qa_data_contract_smoke.py --base-url http://127.0.0.1:8000 --symbol VNM --start 2026-09-14 --end 2026-09-21`.
It checks the served revision, session uniqueness, finite observations and per-row
unit declarations against aggregate certification. It does not independently
certify market prices, corporate-action adjustments or production deployment parity.

### Comparison / Screener / Sector
- `GET /comparison/performance`
- `GET /comparison`
- `GET /comparison/{symbols}` (path alias for symbols CSV)
- `GET /screener/`
- `GET /screener` (no-trailing-slash compatibility route)

- `GET /sectors`
- `GET /sectors/{sector}/stocks` (V50)
- `GET /sectors/top-movers`

Screener responses include `meta.availability`, `meta.screen_scope`, cache/fallback staleness and matched-count metadata. An unavailable provider without a verified fallback returns `data: []`, `meta.availability: "unavailable"` and an error; a successful zero-match screen remains available. Whole-Universe reads require a completed daily symbol-coverage record; symbol-specific reads may still return an unverified row.

Daily screener publication assembles retained, source-certified VND quotes independently of annual ratio enrichment. A completion record requires the exact active symbol set and a positive, dated, unit-certified quote for every row, committed with that record; resumed runs revalidate the durable row set before publication. Missing ratios remain null (existing same-day metrics are retained), and failed optional enrichment has a separate partial `screener_ratio_enrichment` receipt. Quote trade dates are never replaced by materialization time: complete but old observations remain stale. Missing quote coverage withholds the Universe record; classification and capitalization remain unavailable unless supplied by their actual sources.

Whole-Universe reads recheck the receipt's expected symbols against the current active stock set; a later activation or removal invalidates the old certificate. Inactive snapshot leftovers are retained but do not block a new receipt for valid current active rows. Daily price acquisition is bounded to 6,000 elapsed job seconds so retained screener assembly can run before the existing two-hour scheduler deadline; a timeout remains failed/partial with committed counts, not a source-freshness pass.

### Market
- `GET /market/indices`
- `GET /market/world-indices`
- `GET /market/forex-rates`
- `GET /market/commodities`
- `GET /market/top-movers`
- `GET /market/sector-performance`
- `GET /market/heatmap`
- `GET /market/breadth`

- `GET /market/research/rss-feed`

Heatmap responses separate `price_updated_at` from `constituents_as_of`, and return `constituents_stale`, `cached` and `partial`; a fresh price does not prove the constituent partition current. A request-limited live provider response is marked partial. Breadth requires a verified screener Universe; without one it returns an error instead of treating a partial day as the whole market.
Heatmap `market_cap` is a nullable admitted capitalization with its own provenance; `size_value` is the selected sizing metric and `total_size_value` its aggregate. Volume/value sizing does not relabel those metrics as capitalization. `cap_count` counts admitted caps in the returned constituents, not verified whole-Universe coverage.

`GET /market/top-movers` resolves admitted retained last-session SQL rankings before any live-provider acquisition. Rows preserve `source`, `price_source`, `price_unit`, the observation date in `updated_at` / `session_label`, and `is_last_session` / `is_stale`; response-level source/session/staleness describe those selected rows. Retained status does not certify a complete market universe or successful live acquisition. VN30 membership and exchange restrictions apply before ranking and limiting; daily changes use each symbol's prior admitted observation.

Retained inputs and successful top-mover responses use the existing 120-second caches. Serving admitted retained rows does not start an automatic provider refresh, including while those cache entries remain valid. Only absence of admitted retained rows reaches provider acquisition; equivalent requests share occupied provider work until its actual completion, including after a caller timeout or cancellation. Read/provider failures remain explicit and error-bearing responses are not cached as successes.

### News
- `GET /news/feed`
- `GET /news/flow`
- `GET /news/world`
- `GET /news/world/map`
- `GET /news/world/sources`

`/news/flow` uses `published_at` for source publication time, or `null` when
missing/unparseable. Receipt, crawl and storage-update timestamps never replace
publication time; refetching an unchanged article does not renew its source age.
Widget/export provenance separates source `updatedAt` from `fetchedAt`, cached
delivery, coverage and market closure. Missing source dates remain As-of unknown.

World news monitor notes:
- `GET /news/world` returns live RSS/Atom headlines from the maintained Vietnam and global source registry, with optional request-scoped custom RSS via `custom_feed_url` and `custom_source_name`.
- `GET /news/world/map` returns the same live feed grouped by source/coverage geography, including country coordinates, article counts, top category, top sources, and latest articles for map drilldowns. It also accepts request-scoped custom RSS parameters.
- Supported filters are `region=vietnam|asia|us|europe|middleeast|africa|latam|oceania|global`, `category=markets|economy|business|geopolitics|technology`, `language=vi|en`, `source=<source id or domain>`, `custom_feed_url`, `custom_source_name`, `limit`, and `freshness_hours`.
- Every article includes the original article `url`, source homepage `source_url`, feed `feed_url`, source/domain metadata, classification tags, and a `live=true` marker.
- Feed results are deduplicated by canonical URL and headline-token similarity to reduce repeated wire/repost headlines.
- `GET /news/world/sources` returns the maintained source registry so operators can audit source names, domains, homepage links, live feed URLs, and source geography.
- Map buckets include `country_code`, `country_name`, `latitude`, `longitude`, `article_count`, `source_count`, `top_category`, `top_sources`, `latest_headline`, and `latest_articles`.
- Source registry rows include `tier`, `homepage_url`, `feed_urls`, `country_code`, `country_name`, `latitude`, `longitude`, and `map_region`.

Market data notes:
- `GET /market/indices` is a mixed-source snapshot for `VNINDEX`, `VN30`, `HNX`, and `UPCOM`.
- Yahoo Finance is the fast path for mapped symbols. Any required index missing from Yahoo falls back to `vnstock` before persisted DB rows are used as a last-known snapshot.
- Yahoo Vietnam quotes are delayed by the exchange/data-provider terms; they should be treated as delayed market data rather than exchange-native realtime data.
- The web header overlays the snapshot with WebSocket index updates during market hours when the realtime channel is available.

### Listing / Trading / Derivatives
- `GET /listing/symbols`
- `GET /listing/exchanges`
- `GET /listing/groups/{group}`
- `GET /listing/industries`
- `GET /trading/price-board`
- `GET /trading/top-gainers`
- `GET /trading/top-losers`
- `GET /trading/top-volume`
- `GET /trading/top-value`
- `GET /trading/sector-top-movers`
- `GET /derivatives/contracts`
- `GET /derivatives/{symbol}/history`

### Prediction Markets
- `GET /prediction-markets?source=&category=&topic=&search=&limit=50&active=true` — the union over Polymarket / Kalshi / PredictIt / Limitless / Manifold. Phase v2.x adds `search` (substring match on question text) and `topic` (`election`, `macro`, `sports`, `crypto`) for the canonical `extra.canonical_topics` JSON column.
- `GET /prediction-markets/source-health`
- `GET /prediction-markets/movers?window_hours=24&limit=20&direction=up|down|both&exclude_categories=politics,economic`
- `GET /prediction-markets/alerts?window_hours=1&min_movement_bps=200&limit=20`
- `GET /prediction-markets/consensus?query=...`
- `GET /prediction-markets/spread?window=24`
- `GET /prediction-markets/{source}/{source_id}` — exact fresh, genuine contract metadata; 404 when ineligible or absent.
- `GET /prediction-markets/{source}/{source_id}/history?days=30`
- `GET /prediction-markets/cross-calibration` (Phase 10) returns per-topic consensus across all sources and a `sources_agree` flag.
- `GET /prediction-markets/calibration?topic=cpi|fed|recession`
- `GET /prediction-markets/estimate/cpi`
- `GET /prediction-markets/estimate/fed`
- `GET /prediction-markets/estimate/recession`
- `GET /prediction-markets/estimate/macro`

Prediction markets notes:
- Returns persisted external prediction-market contracts (Polymarket, Kalshi, etc.) from bounded live and, for non-active reads, archived market rows, shaped as `{ "count": <int>, "data": [...] }`. The `prediction_market_archive` migration must be applied before deploying this API. Terminal-market archiving is an operator-only dry-run-by-default maintenance action; it is not an automatic API cleanup.
- Filters: `source` (lowercase slug, e.g. `polymarket` or `kalshi`), `active` (bool), `category` (case-insensitive alias such as `economic`, `sports`, `politics`, `general`), `limit` (1-200, default 50).
- Current catalogue reads and estimate transforms use at most 1,000 freshest eligible contracts per source before search/topic/category filters. Calibration filters the full eligible topic set in SQL before its requested `limit` (1–100, default 25); spread and cross-calibration aggregate that set by source in SQL, without transferring all matching market rows. Eligibility remains genuine, active, unclosed, unexpired, and updated within 24 hours. Current lists order by update descending, then ID; inactive/archive lists retain end-date ordering.
- Returns an empty `{ "count": 0, "data": [] }` (not a 500) when the table is absent, so the endpoint is safe to call before the migration is applied.
- `/source-health` keeps all five sources and returns bounded eligible `market_count`/`live_market_count`, associated snapshot counts, and `synced | stale | empty`. Synthetic counts are separate provenance, never current availability. `synced` describes stored snapshots, not successful live provider connectivity or valid prices. Missing tables return empty bootstrap rows; other database failures return 503.
- `/movers` ranks absolute probability movement. Windows below 24 hours use intraday snapshots; longer windows use nightly snapshots. `movement` is signed; `absolute_movement` is its magnitude. `window` remains an alias for `window_hours`; conflicting values return 422.
- `/alerts` returns intraday alerts above `min_movement_bps`. It uses the same `movement`, `absolute_movement`, `window_hours`, and legacy `window` compatibility contract as `/movers`.
- `/consensus?query=...` returns per-source YES prices plus a volume-weighted consensus.
- `/spread` returns Polymarket vs Kalshi consensus on the maintained macro topics with the gap.
- `/history?days=30` returns recorded first-outcome probabilities (legacy field `yes_price`), merging at most 90 daily and 672 intraday records with intraday precedence at duplicate timestamps. No interpolation, gap-filling, or synthetic history. Retained genuine observations remain readable when today's quote vector is unavailable or the catalogue row has been pruned; an existing synthetic catalogue row remains excluded. Historic snapshots lack their original outcome vectors, so older zero observations cannot independently prove valid zero versus missing provider data.
- `/cross-calibration` (Phase 10) returns per-topic consensus across all sources and a `sources_agree` flag.
- `/calibration?topic=...&limit=25` returns explicit topic matches and their arithmetic mean of observed first-outcome probabilities (`null` if none). Calibration, spread, and cross-calibration share case-insensitive token/phrase-bound matching on question and description only. CPI/CPI-U/inflation and Fed/Federal Reserve/FOMC/Powell/rate cut/rate hike are evidence; spaces and hyphens separate phrase words. Opaque slugs, standalone headline/headliner, Federico, and federally legal hemp are not topic evidence. A sports tag does not override explicit macro wording. These persisted-data GETs make no provider requests and do not certify economic probabilities.
- `/estimate/{cpi,fed,recession,macro}` returns the odds-to-estimate quant output. Each endpoint caches its result for 600 seconds; the `macro` endpoint is a composite of the other three plus Polymarket S&P-500 closes. Phase 8 adds a `confidence` field (0-1) to each estimator output.

### Health Probes (Phase 3 / DEF-06/07)
- `GET /health` — the existing detailed readiness heartbeat. Returns the active data backend (`postgres`), Redis status, and Postgres connectivity.
- `GET /health/live` — process liveness. Returns 200 as long as the Python worker is alive; deliberately cheap (no DB or remote calls). Suitable for orchestrator liveness probes.
- `GET /health/ready` — readiness. Returns 200 once a `SELECT 1` succeeds against the configured database; otherwise 503. Suitable for orchestrator readiness probes and the workspace boot preflight.
- `/health`, `/health/live`, and `/health/ready` all set `Cache-Control: public, s-maxage=15, stale-while-revalidate=60` so the Next.js edge proxies can serve repeat checks without round-tripping the backend.
- Next.js edge proxies at `/api/live` and `/api/ready` mirror the backend routes and are safe to surface to public health-check services without leaking backend internals.

### Insider / Alerts
- `GET /insider/{symbol}/deals`
- `GET /insider/recent`
- `GET /insider/{symbol}/sentiment`
- `GET /insider/block-trades`
- `GET /alerts/insider`
- `POST /alerts/{alertId}/read`
- `GET /alerts/settings`

`GET /insider/block-trades` returns the latest retained detector rows, optionally filtered by symbol and bounded by `limit`, with no date filter. The response includes the offset for exchange-local detector `trade_time` values. An empty list does not establish exchange coverage or a publication delay.

### AI / Technical / RS
- `POST /copilot/ask`
- `GET /copilot/suggestions`
- `GET /copilot/prompts`
- `GET /analysis/ta/{symbol}/full`
- `GET /analysis/ta/{symbol}/history`
- `GET /rs/leaders`
- `GET /rs/laggards`
- `GET /rs/gainers`
- `GET /rs/{symbol}`
- `GET /quant/{symbol}?metrics=volume_delta` and `GET /quant/{symbol}/volume-flow`

Volume flow keeps a missing daily delta and its chart point `null`. Monthly means use observed deltas only. The cumulative `basis` distinguishes a full returned-price window from an observed subtotal or unavailable series; it does not certify exchange-session coverage. `current_20d_cumulative_delta` requires all of the last 20 returned price bars to have an observed delta. `divergence_months` is `null` without a comparable month pair or if a compared month has missing deltas. Measured `0` remains valid.

Quant places the latest quote on the Vietnam market date of its source `as_of`, not its receipt date. A quote without a known observation date, or one older than the last retained bar, leaves history unchanged. Missing quote volume can use the retained volume only on the same market date.

### Utility / Admin
- `GET /dashboard/`
- `POST /dashboard/`
- `PATCH /dashboard/{dashboard_id}`
- `DELETE /dashboard/{dashboard_id}`
- `GET /chart-data/{symbol}`
- `GET /admin/data-health`
- `POST /admin/data-health/auto-backfill`

Dashboard persistence notes:
- Frontend dashboard layout, tabs, and per-widget config state are persisted through the dashboard endpoints when the active dashboard has a backend ID.
- Widget-local state that used to live in separate browser keys is being consolidated into widget config so it can follow normal dashboard persistence and migration paths.
- This now covers widget-owned state such as notes, watchlists, price alerts, peer-comparison saved sets, and research-browser saved sources.
- Legacy widget aliases are normalized on load before dashboards are re-saved. Current canonical widget IDs include `ticker_profile`, `unified_financials`, `major_shareholders`, and `database_inspector`.
- Legacy layout caps are also normalized on load, removing stale `maxW`/`maxH` values that used to block manual widget resizing.
- Existing statement, ratio, events, news, and earnings-quality endpoints now also power the new `financial_snapshot` and `earnings_release_recap` widgets; no separate snapshot endpoint is required in the shipped version.
- Screener Pro now sends backend `filters` JSON and `sort` parameters for primary screening and ranking instead of only filtering a prefetched subset in the browser.
- The web app now stores the last active dashboard ID plus the last active tab per dashboard locally, so reloads reopen the latest workspace context instead of only falling back to the configured default tab preference.

Financial statement notes:
- Financial statement periods are normalized to canonical strings before frontend rendering and fallback merge logic. Quarter formats like `2025-Q2`, `Q2/2025`, and `Q2-2025` should converge to one canonical quarter identity.
- Specific-quarter requests such as `Q1`, `Q2`, `Q3`, and `Q4` are intended to return the matching quarter across years after canonical normalization rather than relying on raw provider text matching.
- Frontend financial tables now render periods in ascending chronological order and auto-scroll horizontally to the newest visible periods on first open.
- Current history caps remain intentionally in place for performance; wider default history windows are deferred to a later optimization pass.
- Financial and statement-style widgets now support `USD` display mode with per-year browser-local USD/VND overrides plus admin-managed yearly defaults.
- Effective USD/VND precedence is now `local year override -> admin year default -> admin global fallback -> hardcoded fallback`.
- USD conversion now also applies to selected quote, comparison, and market-value surfaces where the displayed fields are clearly currency-denominated. Pure point/index and TradingView-native surfaces remain separate.
- Quant endpoints now accept `adjustment_mode=raw|adjusted` so adjusted-history behavior can propagate into frontend risk and quant widgets instead of stopping at chart-only consumers.
- Quant endpoints also support benchmark-relative risk calculations through the `benchmark_risk` metric family, including relative drawdown, beta, tracking error, downside deviation, and VaR/CVaR.
- Main historical chart surfaces now render compact corporate-action markers for dividends, splits, and rights-related actions when those dates are available in the loaded window.

Copilot notes:
- The VniAgent prompt library is now expected to be opened from within the copilot sidebar. Global prompt actions route into the sidebar instead of a disconnected standalone modal.
- App-default copilot mode normalizes unsupported legacy provider values back to `openrouter` so stale runtime config does not break AI requests.
- Copilot no longer depends on a browser-minted auth-provider JWT for the streaming chat route, which avoids noisy auth-provider `/account/jwts` CORS failures on deployed web origins.
- Auth-provider JWT mint failures are now cooled down client-side before retrying, so broken auth-provider platform/CORS setups do not spam repeated failing JWT requests on every action.
- The frontend still uses browser-side database-stack session flows for login and account operations, but copilot streaming no longer depends on that JWT mint path.
- When `VNIBB_MCP_URL` is configured in the backend runtime, selected VniAgent runtime context reads now use the dedicated server-side VNIBB MCP companion instead of direct database access.
- The current MCP-backed copilot reads are market snapshot and symbol snapshot retrieval; if the MCP path fails, the backend falls back to direct database-stack context assembly.
- On tighter desktop viewports the VniAgent sidebar is expected to behave as an overlay instead of always shrinking the central workspace.

UI notes:
- Header density is now search-first. Branding and market-index chips are intentionally de-prioritized to preserve search and action controls on lower-resolution screens.

## Request/Response Examples

### 1) Quote

Request:
```http
GET /api/v1/equity/VNM/quote
```

Illustrative stored-response shape (trimmed; not a verification receipt):
```json
{
  "data": {
    "symbol": "VNM",
    "price": 65800,
    "change": 300,
    "changePct": 0.46,
    "volume": 1842100,
    "updated_at": "2026-02-22T00:00:00",
    "price_unit": "VND",
    "as_of": "2026-02-22T00:00:00+07:00",
    "upstream_source": "vnstock_vnd:VCI"
  },
  "meta": {
    "count": 1,
    "source": "postgres:stored_quote",
    "upstream_source": "vnstock_vnd:VCI",
    "as_of": "2026-02-22T00:00:00+07:00",
    "stale": true
  },
  "error": null
}
```

### 2) Screener

Request:
```http
GET /api/v1/screener?exchange=HOSE&limit=50
```

Response (trimmed):
```json
{
  "error": false,
  "data": {
    "rows": [
      { "symbol": "VNM", "market_cap": 137000000000 }
    ],
    "total": 50
  }
}
```

### 3) Peers (V50)

Request:
```http
GET /api/v1/equity/VNM/peers
```

Response (trimmed):
```json
{
  "error": false,
  "data": {
    "symbol": "VNM",
    "peers": ["MCM", "MML", "QNS"]
  }
}
```

### 4) Growth (V50)

Request:
```http
GET /api/v1/equity/VNM/growth?period=quarterly
```

Response (trimmed):
```json
{
  "error": false,
  "data": {
    "revenue_growth": 0.082,
    "earnings_growth": 0.064,
    "period": "quarterly"
  }
}
```

## Deployment Verification Checklist

After backend deployment, run these probes:
- `GET /api/v1/equity/VNM/peers` returns `200`
- `GET /api/v1/equity/VNM/ttm` returns `200`
- `GET /api/v1/equity/VNM/growth` returns `200`
- `GET /api/v1/sectors/banking/stocks` returns `200`
- `GET /api/v1/comparison/VNM,FPT,VCB` returns `200`
- `GET /api/v1/screener` does not redirect (no `307`)
- `GET /api/v1/market/heatmap` returns `200` with either populated sectors or empty-state payload

## Frozen recipient-only research sharing

All four endpoints require an active Supabase bearer session. Each operation verifies issuer, audience, UUID subject/session, timestamps and bounded lifetime, then asks the live issuer `/auth/v1/user` to revalidate the current caller. Configure `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_JWT_SECRET` and `ACTIVE_SESSION_MAX_TTL_SECONDS` (default 3600). Missing authorization returns 401; missing auth configuration or an unavailable issuer returns 503. No anonymous client-ID fallback, public bearer links, stored owner credentials or auth-directory lookup is supported. Successful responses carry `Cache-Control: no-store`; clients send bearer authorization and use `cache: 'no-store'`.
Signed JWT or authoritative issuer responses identifying an anonymous account (`is_anonymous: true`) are rejected even when they otherwise carry a valid authenticated UUID session.

| Method and path | Contract |
|---|---|
| `POST /api/v1/research-shares` | Owner creates an immutable snapshot; returns share metadata (201). Body: `bundle`, `recipient_ids` (1–20 distinct authenticated account UUIDs excluding owner), `expires_at` (timezone-bearing timestamp, future and at most 30 days away). |
| `GET /api/v1/research-shares` | Lists only the current owner's share metadata, including revoked/expired shares; never lists another investor's shares or snapshot text. |
| `GET /api/v1/research-shares/{share_id}` | Owner or named recipient reads the frozen bundle, subject to live identity, expiry, revocation and rights checks on every read. Outsiders/revoked/expired/missing shares return 404 without disclosing existence. |
| `DELETE /api/v1/research-shares/{share_id}` | Owner revokes persistent consent; idempotent and denies recipient mutations. Returns `{ "revoked": true }`. |

Snapshots use Postgres `app_kv` under `research-share:` keys; no migration or second store is needed. Limits: 100 snapshots per owner (including revoked/expired records), 5 MB serialized snapshot, 50 theses, 200 notebook items and 50 references/citations per thesis. PostgreSQL creation serializes per-owner count enforcement with a transaction advisory lock. Payloads are typed `vnibb-thesis-evidence` version 1 bundles; malformed references, duplicate IDs, unsafe credential/instruction fields, executable HTML and recognized credential/model-instruction text are rejected. Text is rendered as escaped text, never executed or sent as model instructions.

**Provider redistribution remains denied.** Browser notebook provenance and client-supplied allowlist labels are not authoritative rights evidence. The service calls the existing Matrix export-rights predicate and denies provider/news/widget/agent/artifact originals, source metadata and citations, even when a client claims synthetic or allowlisted provenance. Source-rights configuration absence is not a release grant. User-authored-only text can be shared when provider evidence is clearly absent; this content classification is neither a legal grant nor proof of origin. Authors must review their text and must not represent copied provider material as authored.

The research transfer modal retains its existing local JSON backup/import workflow. Its sharing controls show an explicit author-only preview with counts of excluded provider originals/citations and require confirmation before freezing thesis text and source-free authored notebook notes. The read-only `/research-shares/{share_id}` web route requires the named account, renders thesis/risk/invalidation/review fields and linked authored notes, and has no editing/import controls. A share URL is an identifier, not an authorization token or source-evidence rights grant.

Owner consent persists after sign-out and ends only at explicit revocation or expiry. Every current caller must have an active issuer-validated session; owner sign-out does not revoke an already granted persistent share. Access already read or copied cannot be recalled; the viewer clears sensitive text on sign-out and revalidates on visibility changes and periodically while open.

Production service-worker routes for research-share API reads and pages are network-only, including cross-origin API hosts. Worker activation removes matching snapshots cached by older versions. Offline access cannot replay a cached private share; this does not recall copies already saved outside the app.

Local verification seams: `apps/api/tests/test_api/test_research_sharing.py`, `apps/web/src/lib/researchSharing.test.ts`, and `apps/web/src/components/research/ResearchShare{Controls,Viewer}.test.tsx`. Production acceptance additionally requires real owner/recipient/outsider issuer accounts; test fixture identities do not certify operator configuration, source licenses or deployment.

