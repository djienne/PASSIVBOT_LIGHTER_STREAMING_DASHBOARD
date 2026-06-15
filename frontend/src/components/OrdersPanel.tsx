import { useDash } from "../lib/store";
import { fmtDuration, fmtPct, fmtUSD } from "../lib/format";

export default function OrdersPanel() {
  const agg = useDash(s => s.orderAggregate);
  const funding = useDash(s => s.funding);
  const fundingTotal = useDash(s => s.fundingTotal);
  const metrics = useDash(s => s.metrics);
  const health = useDash(s => s.health);
  const exchangeName = useDash(s => s.exchangeName);
  const marketExchange = useDash(s => s.marketExchange);

  const totalVolume = metrics?.total_volume_usd ?? null;
  const tradingFees = metrics?.total_trading_fees_usd ?? 0;
  const isHyperliquid = marketExchange === "hyperliquid";
  const opens = metrics?.opens_count ?? 0;
  const dcas = metrics?.dca_count ?? 0;
  const partials = metrics?.partial_exit_count ?? 0;
  const closes = metrics?.closed_trades_count ?? 0;

  return (
    <div className="pane p-4 min-h-[236px] flex flex-col gap-4">
      <div className="flex items-center justify-between">
        <span className="pane-heading">orders (aggregate)</span>
        <span className="text-subtle text-[10px] uppercase tracking-wider">from bot [health]</span>
      </div>

      {agg ? (
        <>
          <div className="grid grid-cols-4 gap-3">
            <Stat label="opens"    value={opens}    hint="distinct position cycles started (a buy while flat)" highlight />
            <Stat label="DCA buys" value={dcas}     hint="follow-up buys while the bot was already long" />
            <Stat label="partial exits" value={partials} hint="sell fills that reduced the position but didn't close it" />
            <Stat label="closes"   value={closes}   hint="full position closes (reduced to zero)" highlight />
          </div>
          <TradingFeesLine isHyperliquid={isHyperliquid} feesUsd={tradingFees} exchangeName={exchangeName} />
          <div className="text-sm font-mono text-subtle">
            Current funding fees (APR): <span className={fundingToneClass(funding?.annualized_apr_pct)}>{fmtPct(funding?.annualized_apr_pct)}</span>
          </div>
          <TotalFundingLine total={fundingTotal} />
          <TotalVolumeLine volumeUsd={totalVolume} />
        </>
      ) : (
        <div className="flex-1 grid place-items-center text-subtle text-sm">
          <div className="flex flex-col items-center gap-2">
            <span>waiting for first [health] heartbeat ({fmtDuration(health?.bot_uptime_seconds)} bot uptime)</span>
            <TradingFeesLine isHyperliquid={isHyperliquid} feesUsd={tradingFees} exchangeName={exchangeName} />
            <span className="text-sm font-mono text-subtle">
              Current funding fees (APR): <span className={fundingToneClass(funding?.annualized_apr_pct)}>{fmtPct(funding?.annualized_apr_pct)}</span>
            </span>
            <TotalFundingLine total={fundingTotal} />
            <TotalVolumeLine volumeUsd={totalVolume} />
          </div>
        </div>
      )}
    </div>
  );
}

function TotalVolumeLine({ volumeUsd }: { volumeUsd: number | null }) {
  if (volumeUsd == null) return null;
  const label =
    volumeUsd >= 1_000_000 ? `${(volumeUsd / 1_000_000).toFixed(2)}M` :
    volumeUsd >= 1_000     ? `${(volumeUsd / 1_000).toFixed(2)}K`     :
    volumeUsd.toFixed(2);
  return (
    <div
      className="text-sm font-mono text-subtle"
      title="Sum of |qty| x price across every fill since the bot started (buys + sells)."
    >
      Total trading volume: <span className="text-text">${label}</span>
    </div>
  );
}

function TradingFeesLine({ isHyperliquid, feesUsd, exchangeName }: { isHyperliquid: boolean; feesUsd: number; exchangeName: string }) {
  // Lighter charges no trading fees, so we keep the original placeholder there.
  if (!isHyperliquid) {
    return (
      <div className="text-xs uppercase tracking-[0.18em] text-bull font-semibold">
        Trading fees tracked on {exchangeName}
      </div>
    );
  }
  // Fees are a cost to us — show as a negative (bear-toned) value, matching the
  // funding "paid" convention. Estimated at the flat 0.0030% Hyperliquid rate.
  return (
    <div
      className="text-sm font-mono text-subtle"
      title="Estimated cumulative trading fees: total fill notional × 0.0030% (flat Hyperliquid maker rate). Approximate."
    >
      Total trading fees since start: <span className="text-bear">{fmtUSD(-feesUsd, 2)}</span>
      <span className="text-dim ml-1">(est.)</span>
    </div>
  );
}

function TotalFundingLine({ total }: { total: import("../lib/types").FundingTotal | null }) {
  if (!total) {
    return (
      <div className="text-xs font-mono text-dim">
        Total funding since start: <span className="text-subtle">estimating...</span>
      </div>
    );
  }
  const paid = total.total_paid_usd;      // + = we paid, − = we received
  // Display sign convention: show a positive number when we RECEIVED (a gain)
  // and a negative number when we PAID (a cost) — matches the PnL convention
  // used across the dashboard.
  const ourPnl = -paid;
  const tone =
    ourPnl > 0 ? "text-bull" :
    ourPnl < 0 ? "text-bear" :
    "text-text";
  const label = paid > 0 ? "paid" : paid < 0 ? "earned" : "net";
  const title =
    total.method === "user_funding"
      ? `${total.samples_count} funding events over ${total.hours_covered}h since first fill · exact realized payments (Hyperliquid userFunding)`
      : `${total.samples_count} hourly samples over ${total.hours_covered}h since first fill · public REST reconstruction (approximate)`;
  return (
    <div
      className="text-sm font-mono text-subtle"
      title={title}
    >
      Total funding fees since start: <span className={tone}>{fmtUSD(ourPnl, 2)}</span>
      <span className="text-dim ml-1">({label})</span>
    </div>
  );
}

function fundingToneClass(apr: number | null | undefined): string {
  if (apr == null) return "text-text";
  if (apr > 0) return "text-bear";
  if (apr < 0) return "text-bull";
  return "text-text";
}

function Stat({ label, value, highlight, hint }: { label: string; value: number; highlight?: boolean; hint?: string }) {
  return (
    <div className="flex flex-col" title={hint}>
      <div className="text-[11px] uppercase tracking-widest text-subtle font-medium">{label}</div>
      <div className={`metric-value text-2xl ${highlight ? "text-accent" : "text-text"}`}>{value}</div>
    </div>
  );
}
