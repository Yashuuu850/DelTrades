import React, { useEffect, useRef } from 'react';
import { CandlestickSeries, ColorType, createChart } from 'lightweight-charts';

export default function MarketChart({ candles = [], liveCandle, label = 'BTCUSD · 1m', theme = 'dark' }) {
  const host = useRef(null);
  const chart = useRef(null);
  const series = useRef(null);
  useEffect(() => {
    if (!host.current) return;
    const instance = createChart(host.current, {
      width: host.current.clientWidth, height: host.current.clientHeight,
      layout: { background: { type: ColorType.Solid, color: theme === 'light' ? '#ffffff' : '#0d131d' }, textColor: theme === 'light' ? '#617084' : '#8390a3', fontFamily: 'Inter, system-ui', fontSize: 11 },
      grid: { vertLines: { color: theme === 'light' ? '#e8edf3' : '#19212e' }, horzLines: { color: theme === 'light' ? '#e8edf3' : '#19212e' } },
      rightPriceScale: { borderColor: theme === 'light' ? '#dfe5ec' : '#202a38' }, timeScale: { borderColor: theme === 'light' ? '#dfe5ec' : '#202a38', timeVisible: true },
      crosshair: { vertLine: { color: '#526178' }, horzLine: { color: '#526178' } },
    });
    const candleSeries = instance.addSeries(CandlestickSeries, {
      upColor: '#29c796', downColor: '#fa6577', borderUpColor: '#29c796', borderDownColor: '#fa6577', wickUpColor: '#29c796', wickDownColor: '#fa6577',
    });
    chart.current = instance; series.current = candleSeries;
    const resize = new ResizeObserver(() => instance.applyOptions({ width: host.current?.clientWidth || 300, height: host.current?.clientHeight || 240 }));
    resize.observe(host.current);
    return () => { resize.disconnect(); instance.remove(); chart.current = null; series.current = null; };
  }, [theme]);
  useEffect(() => {
    if (!series.current) return;
    const normalized = candles.map(c => ({ time: Number(c.time), open: Number(c.open), high: Number(c.high), low: Number(c.low), close: Number(c.close) })).filter(c => c.time && c.open && c.high && c.low && c.close).sort((a,b) => a.time - b.time);
    try { series.current.setData(normalized); if (liveCandle) series.current.update(liveCandle); chart.current?.timeScale().fitContent(); } catch { /* ignore duplicate/out of order live ticks */ }
  }, [candles, liveCandle]);
  return <div className="chart-box"><div className="chart-title"><span className="chart-dot" />{label}<span className="chart-live">LIVE</span></div><div className="chart-canvas" ref={host} /></div>;
}
