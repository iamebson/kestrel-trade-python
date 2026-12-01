import { useEffect, useState } from 'react';
import { RefreshCw, ShieldAlert } from 'lucide-react';
import type {
  BotMode,
  Candle,
  DashboardData,
  IndicatorPoint,
  StrategyItem,
} from '../types/bot.ts';
import { CandlestickChart } from './CandlestickChart.tsx';

interface OverviewViewProps {
  data: DashboardData;
  onRefresh: () => Promise<void>;
  onResetKillSwitch: () => Promise<void>;
  onTestPaperOrder: (strategyId: number, side: 'buy' | 'sell') => Promise<void>;
  onNavigate: (tab: 'overview' | 'strategies' | 'backtest' | 'logs' | 'settings') => void;
}

export function OverviewView({
  data,
  onRefresh,
  onResetKillSwitch,
  onTestPaperOrder,
  onNavigate,
}: OverviewViewProps) {
  const [selectedStrategyId, setSelectedStrategyId] = useState<number>(data.strategies[0]?.id ?? 1);
  const [candles, setCandles] = useState<Candle[]>([]);
  const [indicators, setIndicators] = useState<IndicatorPoint[]>([]);
  const [chartSource, setChartSource] = useState<'coinbase' | 'synthetic_feed'>(data.feedSource);
  const [chartLoading, setChartLoading] = useState<boolean>(true);
  const [orderModeFilter, setOrderModeFilter] = useState<'all' | BotMode>('all');
  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [busyOrder, setBusyOrder] = useState<string | null>(null);

  const selectedStrategy: StrategyItem | undefined =
    data.strategies.find((s) => s.id === selectedStrategyId) ?? data.strategies[0];

  useEffect(() => {
    if (!selectedStrategy) return;
    let cancelled = false;
    setChartLoading(true);
    // Drop the previous strategy's series immediately. Rendering one strategy's
    // indicators under another strategy's label is misleading, and it was what
    // made a switch crash before the payloads stopped carrying nulls.
    setCandles([]);
    setIndicators([]);
    fetch(
      `/api/candles?symbol=${encodeURIComponent(selectedStrategy.symbol)}&timeframe=${encodeURIComponent(
        selectedStrategy.timeframe
      )}&strategyId=${selectedStrategy.id}`
    )
      .then((res) => res.json())
      .then((payload) => {
        if (cancelled) return;
        setCandles(payload.candles ?? []);
        setIndicators(payload.indicators ?? []);
        if (payload.source) setChartSource(payload.source);
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setChartLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedStrategy?.id, selectedStrategy?.symbol, selectedStrategy?.timeframe, data.totalEquity]);

  const filteredOrders =
    orderModeFilter === 'all' ? data.orders : data.orders.filter((o) => o.mode === orderModeFilter);

  const enabledCount = data.strategies.filter((s) => s.is_enabled).length;
  const startingEq = data.dailyMetrics.starting_equity || 10000;
  const pnlPct = (data.dailyMetrics.realized_pnl / startingEq) * 100;

  async function handleTestOrder(strategyId: number, side: 'buy' | 'sell') {
    setBusyOrder(`${strategyId}-${side}`);
    setActionMsg(null);
    try {
      await onTestPaperOrder(strategyId, side);
      setActionMsg(`Simulated ${side.toUpperCase()} check processed through risk guardrails.`);
      await onRefresh();
    } catch (err) {
      setActionMsg((err as Error).message);
    } finally {
      setBusyOrder(null);
    }
  }

  return (
    <div className="space-y-6">
      {data.dailyMetrics.kill_switch_triggered && (
        <div className="bg-red-50 border border-red-200 rounded-lg px-5 py-4 flex flex-wrap items-center justify-between gap-4">
          <div className="flex items-start gap-3">
            <ShieldAlert className="w-5 h-5 text-red-700 shrink-0 mt-0.5" />
            <div>
              <p className="text-sm font-semibold text-red-900">
                Daily Drawdown Kill Switch Active
              </p>
              <p className="text-sm text-red-800 mt-0.5">
                New buy orders are blocked because realized daily loss reached the {data.config.max_daily_drawdown_pct}% limit.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => void onResetKillSwitch()}
            className="px-4 py-2 text-xs font-semibold text-red-900 bg-white border border-red-300 rounded-md hover:bg-red-100 transition-colors whitespace-nowrap shrink-0"
          >
            Reset Kill Switch
          </button>
        </div>
      )}

      {/* 4-column flat metric strip */}
      <section className="bg-white border border-slate-200 rounded-lg grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 divide-y sm:divide-y-0 sm:divide-x divide-slate-200">
        <div className="p-5">
          <p className="text-xs font-medium text-slate-500">Total Account Equity</p>
          <p className="mt-1.5 text-2xl font-semibold text-slate-900 font-mono tabular-nums">
            ${data.totalEquity.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            {data.config.bot_mode === 'live' ? 'Live Ledger' : 'Paper Simulation Ledger'}
          </p>
        </div>

        <div className="p-5">
          <p className="text-xs font-medium text-slate-500">Today Realized PnL</p>
          <p
            className={`mt-1.5 text-2xl font-semibold font-mono tabular-nums ${
              data.dailyMetrics.realized_pnl >= 0 ? 'text-emerald-700' : 'text-red-700'
            }`}
          >
            {data.dailyMetrics.realized_pnl >= 0 ? '+' : '-'}$
            {Math.abs(data.dailyMetrics.realized_pnl).toLocaleString('en-US', {
              minimumFractionDigits: 2,
              maximumFractionDigits: 2,
            })}
          </p>
          <p className="mt-1 text-xs text-slate-500 font-mono tabular-nums">
            {pnlPct >= 0 ? '+' : ''}
            {pnlPct.toFixed(2)}% vs ${startingEq.toLocaleString('en-US', { maximumFractionDigits: 0 })} start
          </p>
        </div>

        <div className="p-5">
          <p className="text-xs font-medium text-slate-500">Risk Guardrails</p>
          <p className="mt-1.5 text-2xl font-semibold text-slate-900 font-mono tabular-nums">
            {data.config.max_position_pct}% / {data.config.max_open_positions} max
          </p>
          <p className="mt-1 text-xs text-slate-500 font-mono tabular-nums">
            Daily stop at -{data.config.max_daily_drawdown_pct}% drawdown
          </p>
        </div>

        <div className="p-5">
          <p className="text-xs font-medium text-slate-500">Active Strategies</p>
          <p className="mt-1.5 text-2xl font-semibold text-slate-900 font-mono tabular-nums">
            {enabledCount} of {data.strategies.length}
          </p>
          <p className="mt-1 text-xs text-slate-500">
            <button
              type="button"
              onClick={() => onNavigate('strategies')}
              className="text-blue-700 hover:underline font-medium"
            >
              Adjust strategy parameters
            </button>
          </p>
        </div>
      </section>

      {/* Primary Chart Panel */}
      <section className="bg-white border border-slate-200 rounded-lg p-4 sm:p-6">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 pb-4 border-b border-slate-200">
          <div className="min-w-0">
            <h2 className="text-base font-semibold text-slate-900">
              Market Candles & Strategy Indicators
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              {selectedStrategy ? `${selectedStrategy.symbol} · ${selectedStrategy.timeframe} timeframe` : 'Select a strategy'}
              <span aria-hidden="true" className="mx-1.5">·</span>
              <span>{chartSource === 'coinbase' ? 'Live Coinbase Exchange feed' : 'Deterministic market feed'}</span>
            </p>
          </div>

          <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-lg overflow-x-auto max-w-full">
            {data.strategies.map((strat) => (
              <button
                key={strat.id}
                type="button"
                onClick={() => setSelectedStrategyId(strat.id)}
                className={`px-3 py-1.5 text-xs font-medium rounded-md transition-colors whitespace-nowrap shrink-0 ${
                  selectedStrategy?.id === strat.id
                    ? 'bg-white text-slate-900 shadow-xs'
                    : 'text-slate-600 hover:text-slate-900'
                }`}
              >
                {strat.symbol} · {strat.display_name.split('(')[0].trim()}
              </button>
            ))}
          </div>
        </div>

        <div className="pt-4">
          {chartLoading && candles.length === 0 ? (
            <div className="h-72 bg-slate-50 rounded-md animate-pulse" />
          ) : (
            <CandlestickChart
              candles={candles}
              indicators={indicators}
              strategyType={selectedStrategy?.strategy_type ?? 'trend_follow'}
              symbol={selectedStrategy?.symbol ?? 'BTC-USD'}
            />
          )}
        </div>
      </section>

      {/* Signals & Balances */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <section className="lg:col-span-2 bg-white border border-slate-200 rounded-lg">
          <div className="px-4 sm:px-6 py-4 border-b border-slate-200 flex items-center justify-between gap-4">
            <div>
              <h2 className="text-base font-semibold text-slate-900">Strategy Signals</h2>
              <p className="text-xs text-slate-500 mt-0.5">
                Deterministic rule evaluation on the latest candle window
              </p>
            </div>
            <button
              type="button"
              onClick={() => void onRefresh()}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-700 border border-slate-200 rounded-md hover:bg-slate-50 transition-colors whitespace-nowrap shrink-0"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              <span>Refresh</span>
            </button>
          </div>

          {actionMsg && (
            <div className="px-4 sm:px-6 py-2.5 bg-slate-50 border-b border-slate-200 text-xs text-slate-700">
              {actionMsg}
            </div>
          )}

          <div className="divide-y divide-slate-200">
            {data.strategies.map((strat) => {
              const snap = data.signals.find((s) => s.strategyId === strat.id);
              const action = snap?.signal.action ?? 'hold';
              const actionColor =
                action === 'buy'
                  ? 'text-emerald-700'
                  : action === 'sell'
                  ? 'text-red-700'
                  : 'text-slate-700';

              return (
                <div key={strat.id} className="px-4 sm:px-6 py-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 sm:gap-4">
                  <div className="space-y-1 min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-semibold text-slate-900">{strat.display_name}</span>
                      <span className="text-xs text-slate-400">·</span>
                      <span className="text-xs font-mono text-slate-600">{strat.symbol} / {strat.timeframe}</span>
                      <span className="text-xs text-slate-400">·</span>
                      <span className={`text-xs font-medium ${strat.is_enabled ? 'text-emerald-700' : 'text-slate-500'}`}>
                        {strat.is_enabled ? 'Enabled' : 'Disabled'}
                      </span>
                    </div>
                    <p className="text-xs text-slate-600">
                      {snap?.signal.reason ?? 'Awaiting first evaluation tick.'}
                    </p>
                  </div>

                  <div className="flex flex-wrap items-center justify-between sm:justify-end gap-3 sm:gap-4 shrink-0">
                    <div className="sm:text-right">
                      <p className={`text-xs font-semibold capitalize ${actionColor}`}>
                        Signal: {action}
                      </p>
                      <p className="text-xs font-mono tabular-nums text-slate-500">
                        {snap ? `$${snap.lastPrice.toLocaleString('en-US', { minimumFractionDigits: 2 })}` : '—'}
                      </p>
                    </div>

                    {data.config.bot_mode === 'paper' && (
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          disabled={busyOrder !== null}
                          onClick={() => void handleTestOrder(strat.id, 'buy')}
                          className="px-2.5 py-1.5 text-xs font-medium text-emerald-800 bg-emerald-50 border border-emerald-200 rounded hover:bg-emerald-100 disabled:opacity-50 whitespace-nowrap"
                        >
                          Test Buy
                        </button>
                        <button
                          type="button"
                          disabled={busyOrder !== null}
                          onClick={() => void handleTestOrder(strat.id, 'sell')}
                          className="px-2.5 py-1.5 text-xs font-medium text-red-800 bg-red-50 border border-red-200 rounded hover:bg-red-100 disabled:opacity-50 whitespace-nowrap"
                        >
                          Test Sell
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </section>

        <section className="bg-white border border-slate-200 rounded-lg">
          <div className="px-4 sm:px-6 py-4 border-b border-slate-200">
            <h2 className="text-base font-semibold text-slate-900">Account Balances</h2>
            <p className="text-xs text-slate-500 mt-0.5">
              {data.config.bot_mode === 'live' ? 'Live mode holdings' : 'Paper simulation holdings'}
            </p>
          </div>
          <div className="divide-y divide-slate-200">
            {data.balances.map((bal) => (
              <div key={bal.asset} className="px-4 sm:px-6 py-3.5 flex items-center justify-between gap-4">
                <div>
                  <p className="text-sm font-semibold text-slate-900">{bal.asset}</p>
                  <p className="text-xs font-mono tabular-nums text-slate-500">
                    {bal.asset === 'USD'
                      ? 'Quote currency'
                      : `@ $${bal.unitPrice.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`}
                  </p>
                </div>
                <div className="text-right font-mono tabular-nums">
                  <p className="text-sm font-medium text-slate-900">
                    {bal.asset === 'USD'
                      ? `$${bal.free.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
                      : bal.free.toFixed(6)}
                  </p>
                  <p className="text-xs text-slate-500">
                    ${bal.usdValue.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                  </p>
                </div>
              </div>
            ))}
          </div>
        </section>
      </div>

      {/* Recent Orders */}
      <section className="bg-white border border-slate-200 rounded-lg overflow-hidden">
        <div className="px-4 sm:px-6 py-4 border-b border-slate-200 flex flex-col sm:flex-row sm:items-center justify-between gap-3 sm:gap-4">
          <div>
            <h2 className="text-base font-semibold text-slate-900">Order History</h2>
            <p className="text-xs text-slate-500 mt-0.5">
              All orders evaluated by the risk manager across backtest, paper, and live adapters
            </p>
          </div>

          <div className="flex items-center gap-1 p-1 bg-slate-100 rounded-lg overflow-x-auto max-w-full">
            {(['all', 'paper', 'backtest', 'live'] as const).map((m) => (
              <button
                key={m}
                type="button"
                onClick={() => setOrderModeFilter(m)}
                className={`px-3 py-1 text-xs font-medium rounded-md capitalize transition-colors whitespace-nowrap shrink-0 ${
                  orderModeFilter === m
                    ? 'bg-white text-slate-900 shadow-xs'
                    : 'text-slate-600 hover:text-slate-900'
                }`}
              >
                {m}
              </button>
            ))}
          </div>
        </div>

        {filteredOrders.length === 0 ? (
          <div className="px-4 sm:px-6 py-12 text-center">
            <p className="text-sm font-medium text-slate-700">No orders recorded for this filter yet.</p>
            <p className="text-xs text-slate-500 mt-1">
              Start the bot in Paper mode, use Test Buy above, or run a historical Backtest to inspect simulated fills.
            </p>
          </div>
        ) : (
          <>
            {/* Mobile Order Cards */}
            <div className="md:hidden divide-y divide-slate-200">
              {filteredOrders.map((ord) => (
                <div key={ord.id} className="p-4 space-y-2 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <span
                        className={`font-semibold capitalize ${
                          ord.side === 'buy' ? 'text-emerald-700' : 'text-red-700'
                        }`}
                      >
                        {ord.side}
                      </span>
                      <span className="font-mono font-semibold text-slate-900">{ord.symbol}</span>
                      <span className="text-slate-400">·</span>
                      <span className="capitalize text-slate-600">{ord.mode}</span>
                    </div>
                    <span
                      className={`capitalize font-medium ${
                        ord.status === 'filled'
                          ? 'text-emerald-700'
                          : ord.status === 'rejected'
                          ? 'text-red-700'
                          : 'text-amber-700'
                      }`}
                    >
                      {ord.status}
                    </span>
                  </div>

                  <div className="flex items-center justify-between font-mono tabular-nums text-slate-700">
                    <span>
                      {ord.qty.toFixed(6)} @ $
                      {ord.price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                    </span>
                    <span
                      className={
                        ord.pnl === null
                          ? 'text-slate-400'
                          : ord.pnl >= 0
                          ? 'text-emerald-700 font-medium'
                          : 'text-red-700 font-medium'
                      }
                    >
                      {ord.pnl === null ? '—' : `${ord.pnl >= 0 ? '+' : '-'}$${Math.abs(ord.pnl).toFixed(2)}`}
                    </span>
                  </div>

                  <p className="text-slate-600 leading-relaxed">{ord.reason ?? '—'}</p>
                  <p className="font-mono tabular-nums text-slate-400">{ord.created_at}</p>
                </div>
              ))}
            </div>

            {/* Desktop Order Table */}
            <div className="hidden md:block overflow-x-auto">
              <table className="w-full text-left border-collapse">
                <thead>
                  <tr className="border-b border-slate-200 bg-slate-50 text-xs font-medium text-slate-500">
                    <th className="py-2.5 px-4">Time</th>
                    <th className="py-2.5 px-4">Mode</th>
                    <th className="py-2.5 px-4">Symbol</th>
                    <th className="py-2.5 px-4">Side</th>
                    <th className="py-2.5 px-4 text-right">Quantity</th>
                    <th className="py-2.5 px-4 text-right">Price</th>
                    <th className="py-2.5 px-4 text-right">PnL</th>
                    <th className="py-2.5 px-4">Status</th>
                    <th className="py-2.5 px-4">Reason</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-200 text-xs">
                  {filteredOrders.map((ord) => (
                    <tr key={ord.id} className="hover:bg-slate-50">
                      <td className="py-2.5 px-4 font-mono tabular-nums text-slate-600 whitespace-nowrap">
                        {ord.created_at}
                      </td>
                      <td className="py-2.5 px-4 capitalize text-slate-700 whitespace-nowrap">{ord.mode}</td>
                      <td className="py-2.5 px-4 font-mono font-medium text-slate-900 whitespace-nowrap">
                        {ord.symbol}
                      </td>
                      <td
                        className={`py-2.5 px-4 font-semibold capitalize whitespace-nowrap ${
                          ord.side === 'buy' ? 'text-emerald-700' : 'text-red-700'
                        }`}
                      >
                        {ord.side}
                      </td>
                      <td className="py-2.5 px-4 text-right font-mono tabular-nums text-slate-800 whitespace-nowrap">
                        {ord.qty.toFixed(6)}
                      </td>
                      <td className="py-2.5 px-4 text-right font-mono tabular-nums text-slate-800 whitespace-nowrap">
                        ${ord.price.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                      </td>
                      <td
                        className={`py-2.5 px-4 text-right font-mono tabular-nums whitespace-nowrap ${
                          ord.pnl === null
                            ? 'text-slate-400'
                            : ord.pnl >= 0
                            ? 'text-emerald-700 font-medium'
                            : 'text-red-700 font-medium'
                        }`}
                      >
                        {ord.pnl === null ? '—' : `${ord.pnl >= 0 ? '+' : '-'}$${Math.abs(ord.pnl).toFixed(2)}`}
                      </td>
                      <td
                        className={`py-2.5 px-4 capitalize font-medium whitespace-nowrap ${
                          ord.status === 'filled'
                            ? 'text-emerald-700'
                            : ord.status === 'rejected'
                            ? 'text-red-700'
                            : 'text-amber-700'
                        }`}
                      >
                        {ord.status}
                      </td>
                      <td className="py-2.5 px-4 text-slate-600 max-w-xs truncate" title={ord.reason ?? ''}>
                        {ord.reason ?? '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </section>
    </div>
  );
}
