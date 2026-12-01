import { useState } from 'react';
import type { Candle, IndicatorPoint } from '../types/bot.ts';

interface CandlestickChartProps {
  candles: Candle[];
  indicators: IndicatorPoint[];
  strategyType: string;
  symbol: string;
}

function formatPrice(val: number): string {
  if (val >= 1000) return val.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (val >= 10) return val.toFixed(2);
  return val.toFixed(4);
}

function formatTimeLabel(ts: number): string {
  const d = new Date(ts);
  return d.toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function CandlestickChart({ candles, indicators, strategyType, symbol }: CandlestickChartProps) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  if (candles.length === 0) {
    return (
      <div className="h-72 flex items-center justify-center text-sm text-slate-500">
        No candle data available for {symbol}.
      </div>
    );
  }

  const width = 880;
  const height = 280;
  const padLeft = 12;
  const padRight = 72;
  const padTop = 16;
  const padBottom = 26;
  const chartW = width - padLeft - padRight;
  const chartH = height - padTop - padBottom;

  let minPrice = Infinity;
  let maxPrice = -Infinity;

  candles.forEach((c, idx) => {
    minPrice = Math.min(minPrice, c.low);
    maxPrice = Math.max(maxPrice, c.high);
    const ind = indicators[idx];
    if (ind) {
      // `!= null` covers both null and undefined. The API omits unavailable
      // values, but a null must never reach Math.min: it coerces to 0 and
      // destroys the price scale.
      if (ind.lower != null) minPrice = Math.min(minPrice, ind.lower);
      if (ind.upper != null) maxPrice = Math.max(maxPrice, ind.upper);
      if (ind.primary != null) {
        minPrice = Math.min(minPrice, ind.primary);
        maxPrice = Math.max(maxPrice, ind.primary);
      }
      if (ind.secondary != null) {
        minPrice = Math.min(minPrice, ind.secondary);
        maxPrice = Math.max(maxPrice, ind.secondary);
      }
    }
  });

  const range = Math.max(maxPrice - minPrice, maxPrice * 0.005);
  minPrice -= range * 0.06;
  maxPrice += range * 0.06;
  const totalRange = maxPrice - minPrice || 1;

  const yFor = (price: number) => padTop + ((maxPrice - price) / totalRange) * chartH;
  const stepX = chartW / candles.length;
  const bodyW = Math.max(2, Math.min(8, stepX * 0.62));

  const buildPath = (getter: (pt: IndicatorPoint) => number | null | undefined): string => {
    let d = '';
    indicators.forEach((pt, idx) => {
      const val = getter(pt);
      // Skip gaps rather than plotting them at zero.
      if (val == null) return;
      const x = padLeft + idx * stepX + stepX / 2;
      const y = yFor(val);
      d += d === '' ? `M ${x.toFixed(1)} ${y.toFixed(1)}` : ` L ${x.toFixed(1)} ${y.toFixed(1)}`;
    });
    return d;
  };

  const primaryPath = buildPath((p) => p.primary);
  const secondaryPath = buildPath((p) => p.secondary);
  const upperPath = buildPath((p) => p.upper);
  const lowerPath = buildPath((p) => p.lower);

  const gridLevels = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
    const price = maxPrice - ratio * totalRange;
    const y = padTop + ratio * chartH;
    return { price, y };
  });

  const activeIdx = hoverIdx !== null && hoverIdx >= 0 && hoverIdx < candles.length ? hoverIdx : candles.length - 1;
  const activeCandle = candles[activeIdx];
  const activeInd = indicators[activeIdx];

  // Normalise "unavailable" to null so every read below uses one check. Values
  // are legitimately absent during an indicator's warm-up window.
  const activePrimary = activeInd?.primary ?? null;
  const activeSecondary = activeInd?.secondary ?? null;
  const activeLower = activeInd?.lower ?? null;
  const activeUpper = activeInd?.upper ?? null;
  const activeRsi = activeInd?.rsi ?? null;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-4 text-xs text-slate-600">
        <div className="flex flex-wrap items-center gap-3 font-mono tabular-nums">
          <span className="font-semibold text-slate-900">{formatTimeLabel(activeCandle.timestamp)}</span>
          <span aria-hidden="true" className="text-slate-300">·</span>
          <span>O {formatPrice(activeCandle.open)}</span>
          <span>H {formatPrice(activeCandle.high)}</span>
          <span>L {formatPrice(activeCandle.low)}</span>
          <span className={activeCandle.close >= activeCandle.open ? 'text-emerald-700 font-medium' : 'text-red-700 font-medium'}>
            C {formatPrice(activeCandle.close)}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-3 sm:gap-4 text-xs text-slate-500">
          {strategyType === 'trend_follow' ? (
            <>
              <span className="inline-flex items-center gap-1.5">
                <span className="inline-block w-3 h-0.5 bg-blue-600" />
                <span>Fast Avg {activePrimary != null ? formatPrice(activePrimary) : '—'}</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="inline-block w-3 h-0.5 bg-amber-600" />
                <span>Slow Avg {activeSecondary != null ? formatPrice(activeSecondary) : '—'}</span>
              </span>
            </>
          ) : (
            <>
              <span className="inline-flex items-center gap-1.5">
                <span className="inline-block w-3 h-0.5 bg-blue-600" />
                <span>{strategyType === 'custom_rule' ? 'Fast Avg' : 'Mean'} {activePrimary != null ? formatPrice(activePrimary) : '—'}</span>
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="inline-block w-3 h-0.5 bg-slate-400" />
                <span>
                  Bands {activeLower != null && activeUpper != null ? `${formatPrice(activeLower)}–${formatPrice(activeUpper)}` : '—'}
                </span>
              </span>
              <span className="font-mono tabular-nums">
                RSI {activeRsi != null ? activeRsi.toFixed(1) : '—'}
              </span>
            </>
          )}
        </div>
      </div>

      <div className="w-full overflow-hidden">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="w-full h-auto select-none touch-pan-y"
          onMouseLeave={() => setHoverIdx(null)}
          onTouchEnd={() => setHoverIdx(null)}
          onMouseMove={(e) => {
            const rect = e.currentTarget.getBoundingClientRect();
            const relX = ((e.clientX - rect.left) / rect.width) * width;
            const idx = Math.floor((relX - padLeft) / stepX);
            if (idx >= 0 && idx < candles.length) {
              setHoverIdx(idx);
            }
          }}
          onTouchMove={(e) => {
            const touch = e.touches[0];
            if (!touch) return;
            const rect = e.currentTarget.getBoundingClientRect();
            const relX = ((touch.clientX - rect.left) / rect.width) * width;
            const idx = Math.floor((relX - padLeft) / stepX);
            if (idx >= 0 && idx < candles.length) {
              setHoverIdx(idx);
            }
          }}
        >
          {gridLevels.map((g, idx) => (
            <g key={idx}>
              <line
                x1={padLeft}
                y1={g.y}
                x2={width - padRight}
                y2={g.y}
                stroke="#E2E8F0"
                strokeWidth="1"
              />
              <text
                x={width - padRight + 8}
                y={g.y + 4}
                fill="#64748B"
                fontSize="10"
                fontFamily="JetBrains Mono, monospace"
              >
                {formatPrice(g.price)}
              </text>
            </g>
          ))}

          {upperPath && (
            <path d={upperPath} fill="none" stroke="#94A3B8" strokeWidth="1.2" strokeDasharray="3 3" />
          )}
          {lowerPath && (
            <path d={lowerPath} fill="none" stroke="#94A3B8" strokeWidth="1.2" strokeDasharray="3 3" />
          )}
          {primaryPath && (
            <path d={primaryPath} fill="none" stroke="#2563EB" strokeWidth="1.6" />
          )}
          {secondaryPath && (
            <path d={secondaryPath} fill="none" stroke="#D97706" strokeWidth="1.6" />
          )}

          {candles.map((c, idx) => {
            const xCenter = padLeft + idx * stepX + stepX / 2;
            const isUp = c.close >= c.open;
            const color = isUp ? '#16A34A' : '#DC2626';
            const yHigh = yFor(c.high);
            const yLow = yFor(c.low);
            const yOpen = yFor(c.open);
            const yClose = yFor(c.close);
            const rectY = Math.min(yOpen, yClose);
            const rectH = Math.max(1.5, Math.abs(yClose - yOpen));

            return (
              <g key={c.timestamp}>
                <line x1={xCenter} y1={yHigh} x2={xCenter} y2={yLow} stroke={color} strokeWidth="1" />
                <rect
                  x={xCenter - bodyW / 2}
                  y={rectY}
                  width={bodyW}
                  height={rectH}
                  fill={color}
                  rx="0.5"
                />
              </g>
            );
          })}

          {hoverIdx !== null && hoverIdx >= 0 && hoverIdx < candles.length && (
            <line
              x1={padLeft + hoverIdx * stepX + stepX / 2}
              y1={padTop}
              x2={padLeft + hoverIdx * stepX + stepX / 2}
              y2={height - padBottom}
              stroke="#0F172A"
              strokeOpacity="0.25"
              strokeWidth="1"
              strokeDasharray="3 3"
            />
          )}

          {[0, Math.floor(candles.length / 2), candles.length - 1].map((idx) => {
            const c = candles[idx];
            if (!c) return null;
            const x = padLeft + idx * stepX + stepX / 2;
            const anchor = idx === 0 ? 'start' : idx === candles.length - 1 ? 'end' : 'middle';
            const label = new Date(c.timestamp).toLocaleTimeString('en-US', {
              hour: '2-digit',
              minute: '2-digit',
            });
            return (
              <text
                key={idx}
                x={x}
                y={height - 6}
                textAnchor={anchor}
                fill="#64748B"
                fontSize="10"
                fontFamily="JetBrains Mono, monospace"
              >
                {label}
              </text>
            );
          })}
        </svg>
      </div>
    </div>
  );
}
