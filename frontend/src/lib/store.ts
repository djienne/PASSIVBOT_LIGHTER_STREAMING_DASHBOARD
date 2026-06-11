import { create } from "zustand";
import type {
  BalanceSnapshot, Bootstrap, BootstrapDelta, Candle, Envelope, FillEvent,
  FundingSnapshot, FundingTotal, HealthSnapshot, MetricsSnapshot, OrderAggregate, PositionView, TimelineEvent,
  StartingCapitalSource, VpsLatencySnapshot,
} from "./types";

export interface DashState {
  schemaVersion: number;
  cursor: number;
  serverTimeOffsetMs: number;
  symbol: string;
  marketId: number;
  marketExchange: "lighter" | "hyperliquid";
  exchangeName: string;
  marketCoin: string;
  displaySymbol: string;
  accountLabel: string;
  accountValue: string;
  startingCapital: number;
  startingCapitalSource: StartingCapitalSource | null;
  baseline: number;

  candles: Candle[];
  candlesDirty: number; // monotonic counter — chart listens for updates

  position: PositionView;
  balance: BalanceSnapshot | null;
  orderAggregate: OrderAggregate | null;
  funding: FundingSnapshot | null;
  fundingTotal: FundingTotal | null;
  metrics: MetricsSnapshot | null;

  timeline: TimelineEvent[];
  lastEventId: string | null;

  health: HealthSnapshot | null;
  marketWsConnected: boolean | null;
  vpsLatency: VpsLatencySnapshot | null;
  wsStatus: "idle" | "connecting" | "open" | "closed";

  debugTrigger: TimelineEvent | null;

  applyBootstrap: (b: Bootstrap) => void;
  applyBootstrapDelta: (b: BootstrapDelta) => void;
  applyEnvelope: (e: Envelope) => void;
  setWSStatus: (s: DashState["wsStatus"]) => void;
  fireDebugWin: () => void;
}

const MAX_TIMELINE = 200;

function nextPositionFromFill(position: PositionView, fill: FillEvent): PositionView {
  let size = position.size;
  let avgEntry = position.avg_entry;

  if (fill.side === "buy") {
    const newSize = size + fill.qty;
    avgEntry = newSize > 0
      ? ((size * avgEntry) + (fill.qty * fill.price)) / newSize
      : fill.price;
    size = newSize;
  } else {
    size = Math.max(0, size - Math.min(fill.qty, size));
    if (size <= 1e-9) {
      size = 0;
      avgEntry = 0;
    }
  }

  return {
    ...position,
    side: size > 0 ? "long" : "flat",
    size: Number(size.toFixed(8)),
    avg_entry: avgEntry,
  };
}

function patchMetricsFromFill(
  metrics: MetricsSnapshot | null,
  nextPosition: PositionView,
  baseline: number,
  fill: FillEvent,
): MetricsSnapshot | null {
  if (!metrics) return null;

  const realized = metrics.realized_pnl + fill.pnl;
  const unrealized = nextPosition.size > 0
    ? (nextPosition.mark - nextPosition.avg_entry) * nextPosition.size
    : 0;
  const total = realized + unrealized;

  return {
    ...metrics,
    realized_pnl: realized,
    unrealized_pnl: unrealized,
    total_pnl: total,
    return_pct: baseline > 0 ? (total / baseline) * 100 : 0,
    days_since_last_trade: Math.max(0, (Date.now() - fill.ts) / 86_400_000),
    ts: Math.max(metrics.ts, fill.ts),
  };
}

export const useDash = create<DashState>((set) => ({
  schemaVersion: 1,
  cursor: 0,
  serverTimeOffsetMs: 0,
  symbol: "SP500",
  marketId: 0,
  marketExchange: "hyperliquid",
  exchangeName: "Hyperliquid",
  marketCoin: "xyz:SP500",
  displaySymbol: "SP500/USDC",
  accountLabel: "Hyperliquid account",
  accountValue: "HL:0x3cf556cdcff082082f683eb7fafd43c4744d8ee6",
  startingCapital: 1000.0,
  startingCapitalSource: null,
  baseline: 1000.0,

  candles: [],
  candlesDirty: 0,

  position: { side: "flat", size: 0, avg_entry: 0, mark: 0 },
  balance: null,
  orderAggregate: null,
  funding: null,
  fundingTotal: null,
  metrics: null,

  timeline: [],
  lastEventId: null,

  health: null,
  marketWsConnected: null,
  vpsLatency: null,
  wsStatus: "idle",

  debugTrigger: null,

  applyBootstrap: (b) => set(() => {
    const startingCapital = b.starting_capital ?? b.baseline;
    return {
      schemaVersion: b.schema_version,
      cursor: b.cursor,
      serverTimeOffsetMs: b.server_time - Date.now(),
      symbol: b.symbol,
      marketId: b.market_id,
      marketExchange: b.market_exchange,
      exchangeName: b.exchange_name,
      marketCoin: b.market_coin,
      displaySymbol: b.display_symbol,
      accountLabel: b.account_label,
      accountValue: b.account_value,
      startingCapital,
      startingCapitalSource: b.starting_capital_source ?? null,
      baseline: startingCapital,
      candles: b.candles,
      candlesDirty: Date.now(),
      position: b.position,
      balance: b.balance,
      orderAggregate: b.order_aggregate,
      funding: b.funding,
      fundingTotal: b.funding_total,
      metrics: b.metrics,
      timeline: b.timeline,
      health: b.health,
      marketWsConnected: b.market_ws_connected ?? b.health?.ws_connected ?? null,
      vpsLatency: b.vps_latency,
    };
  }),

  applyBootstrapDelta: (b) => set((state) => {
    let timeline = state.timeline;
    let lastEventId = state.lastEventId;
    for (const item of b.timeline) {
      if (timeline.find(x => x.event_id === item.event.event_id)) continue;
      timeline = [item.event, ...timeline].slice(0, MAX_TIMELINE);
      lastEventId = item.event.event_id;
    }
    return {
      schemaVersion: b.schema_version,
      cursor: Math.max(state.cursor, b.cursor),
      serverTimeOffsetMs: b.server_time - Date.now(),
      timeline,
      lastEventId,
    };
  }),

  applyEnvelope: (e) => set((state) => {
    switch (e.type) {
      case "hello":
        return { schemaVersion: e.data.v };
      case "candle.update":
      case "candle.new": {
        const c = e.data as Candle;
        // Mirror the candle's latest close into the position snapshot so the
        // Position panel and TopStrip derive unrealized PnL from the same
        // live mark rather than the bootstrap-time snapshot.
        const nextPosition = state.position.mark !== c.c
          ? { ...state.position, mark: c.c }
          : state.position;
        const last = state.candles[state.candles.length - 1];
        if (!last || c.t > last.t) {
          return {
            candles: [...state.candles, c].slice(-4000),
            candlesDirty: Date.now(),
            position: nextPosition,
          };
        }
        if (c.t === last.t) {
          const nextCandles = state.candles.slice(0, -1);
          nextCandles.push(c);
          return { candles: nextCandles, candlesDirty: Date.now(), position: nextPosition };
        }
        return { position: nextPosition };
      }
      case "fill": {
        const f = e.data as FillEvent;
        const nextPosition = nextPositionFromFill(state.position, f);
        const nextMetrics = patchMetricsFromFill(state.metrics, nextPosition, state.baseline, f);
        return nextMetrics
          ? { lastEventId: f.event_id, position: nextPosition, metrics: nextMetrics }
          : { lastEventId: f.event_id, position: nextPosition };
      }
      case "timeline.append": {
        const ev = e.data as TimelineEvent;
        if (state.timeline.find(x => x.event_id === ev.event_id)) return {};
        const next = [ev, ...state.timeline].slice(0, MAX_TIMELINE);
        return { timeline: next, lastEventId: ev.event_id, cursor: Math.max(state.cursor, e.cursor) };
      }
      case "metrics.update":
        return { metrics: e.data as MetricsSnapshot };
      case "balance.update":
        return { balance: e.data as BalanceSnapshot };
      case "order.update":
        return { orderAggregate: e.data as OrderAggregate };
      case "funding.update":
        return { funding: e.data as FundingSnapshot };
      case "funding_total.update":
        return { fundingTotal: e.data as FundingTotal };
      case "health.update": {
        const d = e.data as unknown as (HealthSnapshot | { ws_connected: boolean });
        if ("ts" in d) {
          return {
            health: d,
            marketWsConnected: state.marketWsConnected ?? d.ws_connected,
          };
        }
        if ("ws_connected" in d && state.health) {
          return {
            health: { ...state.health, ws_connected: d.ws_connected },
            marketWsConnected: d.ws_connected,
          };
        }
        if ("ws_connected" in d) return { marketWsConnected: d.ws_connected };
        return {};
      }
      case "market_ws.update":
        return { marketWsConnected: e.data.connected };
      case "vps_latency.update":
        return { vpsLatency: e.data as VpsLatencySnapshot };
      default:
        return {};
    }
  }),

  setWSStatus: (s) => set({ wsStatus: s }),

  fireDebugWin: () => set(() => {
    const now = Date.now();
    const ev: TimelineEvent = {
      event_id: `debug-${now}`,
      ts: now,
      category: "trade",
      label: "debug win",
      side: "sell",
      price: null,
      qty: null,
      pnl: 42,
      win_loss: "win",
      payload: { debug: true },
    };
    return { debugTrigger: ev };
  }),
}));
