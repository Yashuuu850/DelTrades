import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Activity, AlertCircle, ArrowDownRight, ArrowUpRight, Bell, BookOpen, Bot, CandlestickChart, Check, ChevronDown, CircleHelp, Clock3, Command, Download, ExternalLink, Eye, FileClock, LayoutDashboard, Link2, LockKeyhole, Menu, Minus, Moon, MoreHorizontal, PanelLeftClose, Plus, RefreshCw, Search, Settings2, ShieldCheck, SlidersHorizontal, Sparkles, Sun, Wallet, X } from 'lucide-react';
import { get, post, put } from './services/api';
import MarketChart from './components/MarketChart';

const fmt = (n, d=2) => n == null || !Number.isFinite(Number(n)) ? '—' : Number(n).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
const usd = n => n == null ? '—' : `$${fmt(n)}`;
const parseNum = x => Number.isFinite(Number(x)) ? Number(x) : null;

function App() {
  const [page, setPage] = useState('Overview');
  const [health, setHealth] = useState(null);
  const [ticker, setTicker] = useState(null);
  const [chain, setChain] = useState([]);
  const [selected, setSelected] = useState(null);
  const [candles, setCandles] = useState([]);
  const [liveCandle, setLiveCandle] = useState(null);
  const [account, setAccount] = useState(null);
  const [strategy, setStrategy] = useState(null);
  const [history, setHistory] = useState([]);
  const [exitStatus, setExitStatus] = useState(null);
  const [paperPerformance, setPaperPerformance] = useState(null);
  const [error, setError] = useState('');
  const [refreshing, setRefreshing] = useState(false);
  const [streamStatus, setStreamStatus] = useState('connecting');
  const [symbol, setSymbol] = useState('BTCUSD');
  const [timeframe, setTimeframe] = useState('1m');
  const [activeNav, setActiveNav] = useState(false);
  const [savingStrategy, setSavingStrategy] = useState(false);
  const [strategySaved, setStrategySaved] = useState(false);
  const [tradePreview, setTradePreview] = useState(null);
  const [liveAction, setLiveAction] = useState(false);
  const [orderNotice, setOrderNotice] = useState('');
  const [theme, setTheme] = useState(() => localStorage.getItem('delta-theme') || 'dark');

  useEffect(() => { localStorage.setItem('delta-theme', theme); }, [theme]);

  const refresh = useCallback(async () => {
    setRefreshing(true); setError('');
    try {
      const [h, btc, opts, cfg, hist, exits, paperStats] = await Promise.all([get('/health'), get('/market/btc'), get('/market/options'), get('/strategy'), get('/history'), get('/market/options/exit-status'), get('/paper-performance')]);
      setHealth(h); setTicker(btc); setChain(opts); setStrategy(cfg); setHistory(hist); setExitStatus(exits); setPaperPerformance(paperStats);
      try { const acct = await get('/account'); setAccount(acct); } catch { setAccount(null); }
      const candlesResult = await get('/market/candles', { symbol, resolution: timeframe, limit: 240 });
      setCandles(candlesResult);
      const selection = await get('/strategy/selection'); setSelected(selection);
    } catch (e) { setError(e?.response?.data?.detail || e.message || 'Could not reach the backend or Delta Exchange'); }
    finally { setRefreshing(false); }
  }, [symbol, timeframe]);

  useEffect(() => { refresh(); const timer = setInterval(refresh, 15000); return () => clearInterval(timer); }, [refresh]);
  useEffect(() => {
    if (!selected?.call?.symbol || !selected?.put?.symbol) { setTradePreview(null); return; }
    let current = true;
    post('/trading/preview', { call_symbol: selected.call.symbol, put_symbol: selected.put.symbol })
      .then(data => { if (current) setTradePreview(data); })
      .catch(() => { if (current) setTradePreview(null); });
    return () => { current = false; };
  }, [selected]);
  useEffect(() => {
    const base = (import.meta.env.VITE_API_URL || 'http://localhost:8000/api').replace(/^http/, 'ws').replace(/\/api$/, '');
    let socket, stopped = false, retry;
    const connect = () => {
      if (stopped) return;
      socket = new WebSocket(`${base}/api/stream`);
      socket.onopen = () => setStreamStatus('connected');
      socket.onclose = () => { setStreamStatus('disconnected'); retry = setTimeout(connect, 2500); };
      socket.onerror = () => socket.close();
      socket.onmessage = event => {
        try {
          const data = JSON.parse(event.data);
          if (data.type === 'connection') { setStreamStatus(data.status); return; }
          if (data.type === 'ticker' && data.d) {
            const btc = data.d.find(x => x.s === 'BTCUSD');
            if (btc) setTicker(old => ({ ...(old || {}), symbol: btc.s, close: btc.ohlc?.[3], spot_price: data.sp || old?.spot_price, ltp_change_24h: btc.m24hc, mark_price: btc.m, quotes: { best_bid: btc.q?.[2], best_ask: btc.q?.[0] } }));
          }
          if (data.type === 'spot_price' && data.sy === '.DEXBTUSD') setTicker(old => ({ ...(old || {}), spot_price: data.p }));
          if (data.type === 'candlestick_1m' && data.sy === 'BTCUSD') setLiveCandle({ time: Math.floor(Number(data.ts)/1e6), open: Number(data.o), high: Number(data.h), low: Number(data.l), close: Number(data.c) });
        } catch { /* malformed exchange payload is ignored; REST snapshot remains visible */ }
      };
    };
    connect(); return () => { stopped = true; clearTimeout(retry); socket?.close(); };
  }, []);

  const rows = useMemo(() => chain.map(x => ({...x, bid: parseNum(x.quotes?.best_bid), ask: parseNum(x.quotes?.best_ask), mark: parseNum(x.mark_price)})), [chain]);
  const price = parseNum(ticker?.spot_price) ?? parseNum(ticker?.close);
  const nav = [
    {name:'Overview', icon:LayoutDashboard}, {name:'Options Chain',icon:BookOpen}, {name:'Strategy',icon:SlidersHorizontal},
    {name:'Positions',icon:Activity}, {name:'Analytics',icon:Activity}, {name:'Trade History',icon:FileClock}, {name:'Settings',icon:Settings2},
  ];
  const change = parseNum(ticker?.ltp_change_24h);
  const activeTrade = history.find(x => ['open','urgent_recovery_required','urgent_close_required'].includes(x.state));
  const privateAccountError = Object.values(account?.errors || {}).find(Boolean);
  const privateAccountReady = Boolean(health?.credentials_configured) && !privateAccountError;
  const privateAccountLabel = !health ? 'CHECKING' : !health.credentials_configured ? 'NOT SET' : privateAccountError ? 'CHECK ACCESS' : account ? 'READY' : 'CHECKING';
  const privateAccountHint = !health ? 'Checking backend configuration' : !health.credentials_configured ? 'Backend has not loaded keys; restart it from the backend folder' : privateAccountError ? privateAccountError : account ? 'Read-only account request succeeded' : 'Checking Delta account access';
  const saveStrategy = async event => {
    event.preventDefault(); setSavingStrategy(true); setStrategySaved(false); setError('');
    try { const saved = await put('/strategy', strategy); setStrategy(saved); setStrategySaved(true); }
    catch (e) { setError(e?.response?.data?.detail || e.message || 'Could not save strategy configuration'); }
    finally { setSavingStrategy(false); }
  };
  const armLiveTrading = async () => {
    if (!window.confirm('This enables real-money Delta orders. Orders will still require a separate confirmation. Continue?')) return;
    setLiveAction(true); setError('');
    try { const result = await post('/trading/arm', { confirmation: 'ENABLE LIVE TRADING' }); setHealth(old => ({ ...(old || {}), live_trading_armed: result.armed })); setOrderNotice('Live orders are armed for this backend session.'); }
    catch (e) { setError(e?.response?.data?.detail || e.message); }
    finally { setLiveAction(false); }
  };
  const disarmLiveTrading = async () => {
    setLiveAction(true);
    try { await post('/trading/disarm', {}); setHealth(old => ({ ...(old || {}), live_trading_armed: false })); setOrderNotice('Live orders disarmed.'); }
    catch (e) { setError(e?.response?.data?.detail || e.message); }
    finally { setLiveAction(false); }
  };
  const buySelectedStraddle = async () => {
    if (!selected || !tradePreview?.quantity_per_leg) return;
    const prompt = `Place REAL Delta BUY orders for ${tradePreview.quantity_per_leg} contract(s) per leg?\n\n${selected.call.symbol} + ${selected.put.symbol}\nEstimated total: ${usd(tradePreview.estimated_total_usd)} including estimated fees.\nMaximum budget: ${usd(tradePreview.budget_usd)}.\n\nThis uses your existing Delta USD wallet balance.`;
    if (!window.confirm(prompt)) return;
    setLiveAction(true); setError(''); setOrderNotice('');
    try {
      const confirmation = `BUY ${selected.call.symbol} + ${selected.put.symbol}`;
      const result = await post('/trading/buy-straddle', { call_symbol: selected.call.symbol, put_symbol: selected.put.symbol, budget_usd: tradePreview.budget_usd, confirmation });
      setOrderNotice(`Delta order result: ${result.state}; matched quantity ${result.quantity} per leg.`); await refresh();
    } catch (e) { setError(e?.response?.data?.detail || e.message); }
    finally { setLiveAction(false); }
  };
  const closeStraddle = async (callSymbol, putSymbol) => {
    if (!callSymbol || !putSymbol) return;
    if (!window.confirm(`Place REAL reduce-only close orders for ${callSymbol} and ${putSymbol}?`)) return;
    setLiveAction(true); setError(''); setOrderNotice('');
    try {
      const confirmation = `CLOSE ${callSymbol} + ${putSymbol}`;
      const result = await post('/trading/close-straddle', { call_symbol: callSymbol, put_symbol: putSymbol, confirmation });
      setOrderNotice(`Delta confirmed the close. Status: ${result.state}.`); await refresh();
    } catch (e) { setError(e?.response?.data?.detail || e.message); }
    finally { setLiveAction(false); }
  };

  return <div className="app-shell" data-theme={theme}>
    <aside className={`sidebar ${activeNav?'sidebar-open':''}`}>
      <div className="brand"><div className="brand-mark"><CandlestickChart size={19}/></div><div><strong>delta<span>.</span></strong><small>OPTIONS TERMINAL</small></div><button className="icon-btn side-close" onClick={()=>setActiveNav(false)}><PanelLeftClose size={16}/></button></div>
      <div className="workspace-label">WORKSPACE <ChevronDown size={13}/></div>
      <div className="account-switch"><div className="exchange-avatar">Δ</div><div><b>Delta Exchange</b><small>India · Production</small></div><MoreHorizontal size={17}/></div>
      <div className="nav-label">TRADING</div>
      <nav>{nav.map(({name,icon:Icon})=><button key={name} className={`nav-item ${page===name?'selected':''}`} onClick={()=>{setPage(name);setActiveNav(false);const target={'Overview':'.page-heading','Options Chain':'.chain-panel','Strategy':'.strategy-config','Positions':'.exit-monitor-panel','Analytics':'.analytics-panel','Trade History':'.activity-panel','Settings':'.status-panel'}[name];document.querySelector(target)?.scrollIntoView({behavior:'smooth',block:'start'})}}><Icon size={17}/><span>{name}</span>{name==='Positions'&&account?.positions?.length>0&&<em>{account.positions.length}</em>}</button>)}</nav>
      <div className="sidebar-bottom"><div className="secure-box"><div><ShieldCheck size={16}/><b>Secure connection</b></div><p>Keys stay on your backend. Trading requires two explicit switches.</p><span><i/> API credentials {health?.credentials_configured?'configured':'not configured'}</span></div><button className="nav-item"><CircleHelp size={17}/><span>Documentation</span><ExternalLink size={13}/></button><div className="user-card"><div className="user-avatar">T</div><div><b>Trader</b><small>Local workspace</small></div><MoreHorizontal size={17}/></div></div>
    </aside>

    <main className="main-area">
      <header className="topbar"><div className="crumb"><button className="icon-btn mobile-menu" onClick={()=>setActiveNav(!activeNav)}><Menu size={18}/></button><span>Workspace</span><span className="crumb-slash">/</span><b>{page}</b></div><div className="top-actions"><div className="searchbox"><Search size={15}/><span>Search anything</span><kbd>⌘ K</kbd></div><button className="icon-btn" aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`} title={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`} onClick={()=>setTheme(theme === 'dark' ? 'light' : 'dark')}>{theme === 'dark' ? <Sun size={17}/> : <Moon size={17}/>}</button><button className="icon-btn"><Bell size={17}/><i className="notification-dot"/></button><span className="top-divider"/><button className="help-btn"><CircleHelp size={16}/> Help center</button></div></header>

      <section className="content">
        <div className="page-heading"><div><div className="eyebrow"><span className="green-pulse"/> LIVE MARKETS <span className="eyebrow-line"/> DELTA INDIA</div><h1>{page==='Overview'?'Market overview':page}</h1><p>{page==='Overview'?'Monitor BTC options, straddle conditions and account connectivity.':'Live exchange data and strategy controls.'}</p></div><div className="heading-actions"><span className={`connection-pill ${streamStatus==='connected'?'on':''}`}><i/>{streamStatus==='connected'?'Feed connected':'Feed '+streamStatus}</span><button className="secondary-btn" onClick={refresh} disabled={refreshing}><RefreshCw size={15} className={refreshing?'spin':''}/> Refresh</button></div></div>

        {error&&<div className="error-banner"><AlertCircle size={17}/><div><b>Market data unavailable</b><span>{error}</span></div><button className="icon-btn" onClick={()=>setError('')}><X size={16}/></button></div>}

        <section className="panel activity-panel exit-monitor-panel analytics-panel"><div className="panel-head"><div><h2>Paper strategy analytics</h2><p>{exitStatus?.enabled?'Monitoring associated open trades':'Statistical exit monitoring is OFF'} · totals use completed paper exits only</p></div><span className="config-lock">PAPER ONLY · {exitStatus?.enabled?'ON':'OFF'}</span></div>
          <div className="table-footer"><span>{paperPerformance?.total_exit_signals||0} exit signals</span><span>{paperPerformance?.blocked_exit_signals||0} blocked signals</span><span>{paperPerformance?.total_paper_exits||0} completed paper exits</span><span>{paperPerformance?.incomplete_paper_exits||0} incomplete</span></div>
          <div className="table-footer"><span>Gross realised P&amp;L: {paperPerformance?.gross_realised_pnl==null?'Unknown':usd(paperPerformance.gross_realised_pnl)}</span><span>Known subtotal: {usd(paperPerformance?.known_gross_realised_pnl_subtotal)}</span><span>Wins {paperPerformance?.winning_paper_exits||0} · losses {paperPerformance?.losing_paper_exits||0}</span><span>Net P&amp;L: {paperPerformance?.net_realised_pnl==null?'Unknown fees':usd(paperPerformance.net_realised_pnl)}</span></div>
          <div className="table-footer"><span>Stored log parse: {paperPerformance?.reliability_summary?.records_recoverable?'OK':'REVIEW'}</span><span>Duplicate signal/exit/fill records: {paperPerformance?.reliability_summary?.duplicate_signal_observations||0}/{paperPerformance?.reliability_summary?.duplicate_paper_exit_observations||0}/{paperPerformance?.reliability_summary?.duplicate_paper_fills||0}</span><span>Market feed: {paperPerformance?.market_data_reliability?.connection_status||'unknown'} · reconnects {paperPerformance?.market_data_reliability?.reconnection_count||0}</span><span>Fresh quotes {paperPerformance?.market_data_reliability?.valid_quote_count||0} · long-duration reliability not assessed</span></div>
          <div className="table-footer"><span>Background monitor: {paperPerformance?.paper_monitor?.running?'running':'stopped'} · interval {paperPerformance?.paper_monitor?.interval_seconds??15}s</span><span>Last cycle started: {paperPerformance?.paper_monitor?.last_started_at||'Not yet observed'}</span><span>Last cycle completed: {paperPerformance?.paper_monitor?.last_completed_at||'Not yet completed'}</span><span>Cycles {paperPerformance?.paper_monitor?.iteration_count??0} · last error {paperPerformance?.paper_monitor?.last_error||'none'}</span></div>
          {!exitStatus?.items?.length?<div className="activity-empty"><div><Activity size={18}/></div><span><b>{exitStatus?.enabled?'No eligible associated open trades':'Exit strategy is disabled'}</b><small>Enable statistical exits in Strategy settings to start monitoring.</small></span></div>:exitStatus.items.map(item=><div className="activity-row" key={item.trade_id}><div className="activity-dot"><Activity size={14}/></div><span><b>Trade #{item.trade_id} · {item.exit_strategy} · {item.decision?.decision}</b><small>{item.signal?.reason} · confirmation {item.confirmation?.count}/{item.confirmation?.required} · {item.decision?.reason}</small><small>Evaluated: {item.signal?.evaluated_at||'Timestamp unavailable'}</small><small>Position: {item.position_verification||'unverified'} · paper: {item.paper_exit_status||'not started'} · {item.paper_exit_reason||''}</small><small>Estimated paper exit value: {item.valuation?.combined?.gross_liquidation_value==null?'Unavailable':usd(item.valuation.combined.gross_liquidation_value)}</small></span><strong>{item.signal?.generated?'SIGNAL':'HOLD'}</strong></div>)}
          <div className="panel-head"><div><h2>By exit condition</h2><p>Partial exits are listed separately and excluded from completed-exit counts.</p></div></div>
          {paperPerformance?.grouped_by_exit_condition?.map(group=><div className="activity-row" key={group.exit_condition}><div className="activity-dot"><Activity size={14}/></div><span><b>{group.exit_condition}</b><small>{group.completed_exits} completed · {group.incomplete_exits} incomplete · {group.signals} signals · {group.blocked_signals} blocked</small><small>Wins {group.winning_exits} · losses {group.losing_exits} · known gross subtotal {usd(group.known_gross_pnl_subtotal)} · unknown gross {group.unknown_gross_pnl_exits}</small></span></div>)}
          <div className="panel-head"><div><h2>Recent paper exit history</h2><p>Simulated fills only</p></div></div>
          {paperPerformance?.recent_paper_exits?.map((record,index)=><div className="activity-row" key={`${record.trade_id}-${record.timestamp}-${index}`}><div className="activity-dot"><Clock3 size={14}/></div><span><b>Trade #{record.trade_id} · {record.exit_condition} · {record.status}</b><small>{record.timestamp||'Timestamp unavailable'} · {record.reason||'No exit reason recorded'}</small><small>{record.fills.map(fill=>`${fill.symbol}: ${fill.quantity} × ${fmt(fill.price)} exit / ${fmt(fill.entry_price)} entry`).join(' · ')||'No filled quantity'} · fees {record.fees_known?'known':'unknown'}</small></span><strong>{record.complete?'COMPLETE':'INCOMPLETE'}</strong></div>)}
          <div className="risk-note"><ShieldCheck size={15}/><span>Only verified positions and fresh option quotes can reach paper execution. Automated exits never submit real orders.</span></div>
        </section>

        <div className="stat-grid">
          <div className="stat-card lead-stat"><div className="stat-top"><span>BTC INDEX PRICE</span><span className="live-label"><i/>LIVE</span></div><div className="stat-value">{price?usd(price,0):'—'}</div><div className={`stat-change ${change<0?'negative':''}`}>{change!=null&& (change>=0?<ArrowUpRight size={15}/>:<ArrowDownRight size={15}/>)}{change!=null?`${fmt(change)}%`:'Waiting for Delta data'}<span>past 24h</span></div><div className="sparkline"><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/><span/></div></div>
          <div className="stat-card"><div className="stat-top"><span>WALLET BALANCE</span><Wallet size={15}/></div><div className="stat-value">{account?.balances?.length?`${fmt(account.balances[0].balance)} ${account.balances[0].asset_symbol}`:'—'}</div><div className="stat-foot">{account?'First asset returned by Delta':'Connect read-only API credentials'}</div></div>
          <div className="stat-card"><div className="stat-top"><span>AVAILABLE BALANCE</span><LockKeyhole size={15}/></div><div className="stat-value">{account?.balances?.length?`${fmt(account.balances[0].available_balance)} ${account.balances[0].asset_symbol}`:'—'}</div><div className="stat-foot">No assets are combined</div></div>
          <div className="stat-card"><div className="stat-top"><span>OPEN POSITIONS</span><Activity size={15}/></div><div className="stat-value">{account?.positions?.length??'—'}</div><div className="stat-foot">{account?`${account.environment?.toUpperCase()} account`:'Account data unavailable'}</div></div>
          <div className="stat-card"><div className="stat-top"><span>OPEN ORDERS</span><Activity size={15}/></div><div className="stat-value">{account?.orders?.length??'—'}</div><div className="stat-foot">Read-only exchange snapshot</div></div>
          <div className="stat-card"><div className="stat-top"><span>RECENT FILLS</span><Activity size={15}/></div><div className="stat-value">{account?.fills?.length??'—'}</div><div className="stat-foot">Read-only exchange history</div></div>
        </div>

        <div className="dashboard-grid">
          <section className="panel chart-panel"><div className="panel-head"><div><h2>BTC price action</h2><p>Delta Exchange live market · candles</p></div><div className="chart-controls"><div className="segmented">{['1m','3m','5m','15m'].map(t=><button key={t} className={timeframe===t?'active':''} onClick={()=>setTimeframe(t)}>{t}</button>)}</div><button className="icon-btn"><MoreHorizontal size={18}/></button></div></div><MarketChart candles={candles} liveCandle={liveCandle} label={`${symbol} · ${timeframe}`} theme={theme}/></section>
          <section className="panel signal-panel"><div className="panel-head"><div><h2>Straddle selector</h2><p>Matched from live BTC option tickers</p></div><span className="selector-icon"><Sparkles size={15}/></span></div>
            {selected?<><div className="pair-badge"><Check size={14}/> SAME STRIKE + EXPIRY</div><div className="pair-contract"><div className="contract-icon call">C</div><div><small>CALL · {selected.call.symbol}</small><b>{usd(selected.call.ask*selected.call.contract_value)} <span>premium / contract</span></b><small>Exchange ask {fmt(selected.call.ask)} × {fmt(selected.call.contract_value,3)} BTC</small></div><div className="contract-liquidity">{selected.call.spread_percent?.toFixed(1)}%<small>spread</small></div></div><div className="pair-contract"><div className="contract-icon put">P</div><div><small>PUT · {selected.put.symbol}</small><b>{usd(selected.put.ask*selected.put.contract_value)} <span>premium / contract</span></b><small>Exchange ask {fmt(selected.put.ask)} × {fmt(selected.put.contract_value,3)} BTC</small></div><div className="contract-liquidity">{selected.put.spread_percent?.toFixed(1)}%<small>spread</small></div></div><div className="premium-box"><span>PAIR PREMIUM · ONE CONTRACT EACH</span><b>{usd(selected.combined_premium_usd)}</b><small>Strike {fmt(selected.strike,0)} · expiry {selected.expiry} · before fees</small></div></>:<div className="empty-state"><div className="empty-icon"><Search size={19}/></div><b>No eligible straddle pair</b><p>Delta returned no same-strike, same-expiry pair inside your total premium limit.</p><button onClick={()=>setPage('Strategy')}>Review filters <ArrowUpRight size={14}/></button></div>}
            <div className="risk-note"><ShieldCheck size={15}/><span>Orders use your existing Delta USD wallet. Estimated budget includes live product fees; final debit is confirmed by Delta.</span></div>
            <div className="live-order-box"><div className="live-order-head"><span className={health?.live_trading_armed?'armed-dot':'locked-dot'}/><b>{health?.live_trading_armed?'LIVE ORDERS ARMED':'LIVE ORDERS DISARMED'}</b><small>Max total spend $3.00 USD</small></div>
              {!health?.live_trading_armed?<button className="arm-button" disabled={liveAction||health?.read_only_mode} onClick={armLiveTrading}><ShieldCheck size={14}/>{health?.read_only_mode?'Demo account is read-only':health?.live_trading_configured?'Enable live trading':'Set LIVE_TRADING_ENABLED=true first'}</button>:<div className="live-action-row"><button className="buy-button" disabled={liveAction||!selected||!tradePreview?.quantity_per_leg||tradePreview.available_usd==null||tradePreview.available_usd<tradePreview.estimated_total_usd} onClick={buySelectedStraddle}><ArrowUpRight size={14}/>{liveAction?'Working…':`Buy straddle · ${tradePreview?.quantity_per_leg||0} ×`}</button><button className="disarm-button" disabled={liveAction} onClick={disarmLiveTrading}>Disarm</button></div>}
              {tradePreview&&<div className="cost-preview"><span>{tradePreview.quantity_per_leg} contract(s) per leg · estimated {usd(tradePreview.estimated_total_usd)}</span><span>{tradePreview.available_usd==null?'USD wallet unavailable':`Available ${usd(tradePreview.available_usd)}`}</span></div>}
              {activeTrade&&account?.positions?.some(p=>[activeTrade.call_symbol,activeTrade.put_symbol].includes(p.product_symbol||p.symbol))&&<button className="close-button" disabled={liveAction||!health?.live_trading_armed} onClick={()=>closeStraddle(activeTrade.call_symbol,activeTrade.put_symbol)}>Close open straddle · reduce only</button>}
              {orderNotice&&<div className="order-notice">{orderNotice}</div>}
            </div>
          </section>
        </div>

        <section className="panel chain-panel"><div className="panel-head chain-heading"><div><h2>BTC options chain</h2><p>{rows.length?`${rows.length} live contracts from Delta Exchange`:'Waiting for live option contracts'}</p></div><div className="table-actions"><span className="filter-control"><SlidersHorizontal size={14}/> Filters</span><span className="filter-control"><Search size={14}/> Search</span><button className="icon-btn"><Download size={16}/></button></div></div>
          <div className="table-scroll"><table><thead><tr><th>CONTRACT</th><th>TYPE</th><th className="right">STRIKE</th><th>EXPIRY</th><th className="right">BID</th><th className="right">ASK</th><th className="right">MARK</th><th className="right">VOLUME</th><th className="right">OPEN INT.</th><th>LIQUIDITY</th></tr></thead><tbody>
            {rows.slice(0,12).map(r=>{const chosen=selected&&(r.symbol===selected.call.symbol||r.symbol===selected.put.symbol);const type=r.contract_type==='call_options'?'CALL':'PUT';return <tr key={r.symbol} className={chosen?'highlight-row':''}><td><b>{r.symbol}</b>{chosen&&<span className="selected-tag">SELECTED</span>}</td><td><span className={`type-pill ${type.toLowerCase()}`}>{type}</span></td><td className="right">{fmt(r.strike_price,0)}</td><td>{r.settlement_time?.slice(0,10)||r.expiry_date||'—'}</td><td className="right">{fmt(r.bid)}</td><td className="right">{fmt(r.ask)}</td><td className="right">{fmt(r.mark)}</td><td className="right">{fmt(r.volume||0,0)}</td><td className="right">{fmt(r.oi||0,0)}</td><td><span className={`liq ${r.bid&&r.ask?'good':'poor'}`}><i/>{r.bid&&r.ask?'Quoted':'No quote'}</span></td></tr>})}
            {!rows.length&&<tr><td colSpan="10" className="table-empty">{error?'Delta data could not be loaded':'Loading real BTC options…'}</td></tr>}
          </tbody></table></div><div className="table-footer"><span>Showing {Math.min(rows.length,12)} of {rows.length} contracts</span><span>Prices and units are supplied by Delta Exchange</span></div>
        </section>

        <div className="bottom-grid"><section className="panel status-panel"><div className="panel-head"><div><h2>Connection status</h2><p>Delta {health?.delta_environment||'production'} environment</p></div><button className="icon-btn"><MoreHorizontal size={18}/></button></div><div className="status-row"><div className="status-symbol"><Link2 size={16}/></div><span><b>Delta REST API</b><small>{health?.rest_endpoint||'Endpoint unavailable'}</small></span><em className={error?'status-bad':'status-good'}>{error?'ERROR':'CONNECTED'}</em></div><div className="status-row"><div className="status-symbol"><Activity size={16}/></div><span><b>Public WebSocket</b><small>{health?.public_websocket_endpoint||'Endpoint unavailable'}</small></span><em className={streamStatus==='connected'?'status-good':'status-warn'}>{streamStatus.toUpperCase()}</em></div><div className="status-row"><div className="status-symbol"><LockKeyhole size={16}/></div><span><b>Private account access</b><small>{privateAccountHint} · private socket {health?.private_websocket_endpoint||'unavailable'}</small></span><em className={privateAccountReady?'status-good':privateAccountLabel==='CHECK ACCESS'?'status-warn':'status-muted'}>{privateAccountLabel}</em></div></section>
          <section className="panel activity-panel"><div className="panel-head"><div><h2>Recent activity</h2><p>Persisted strategy records</p></div><button className="text-btn" onClick={()=>setPage('Trade History')}>View history <ArrowUpRight size={14}/></button></div>{history.length?history.slice(0,4).map(x=><div className="activity-row" key={x.id}><div className="activity-dot"><Clock3 size={14}/></div><span><b>{x.state} · {x.call_symbol}</b><small>{new Date(x.created_at).toLocaleString()}</small></span><strong>{x.realised_pnl==null?'—':usd(x.realised_pnl)}</strong></div>):<div className="activity-empty"><div><FileClock size={18}/></div><span><b>No completed trade records</b><small>Records will appear after an exchange-confirmed trade.</small></span></div>}</section></div>
        <section className="panel strategy-config"><div className="panel-head"><div><h2>Strategy configuration</h2><p>Saved locally in SQLite · configuration only in this build</p></div><span className="config-lock"><LockKeyhole size={13}/> EXECUTION DISABLED</span></div>
          {strategy&&<form className="config-form" onSubmit={saveStrategy}>
            <label>Timeframe<select value={strategy.timeframe} onChange={e=>setStrategy({...strategy,timeframe:e.target.value})}>{['1m','3m','5m','15m'].map(x=><option key={x}>{x}</option>)}</select></label>
            <label>Max premium <small>USD total · both legs</small><input type="number" step="0.01" min="0.01" max="3" value={strategy.max_combined_premium} onChange={e=>setStrategy({...strategy,max_combined_premium:Number(e.target.value)})}/></label>
            <label>Max quantity <small>contracts per leg</small><input type="number" min="1" max="100" step="1" value={strategy.quantity} onChange={e=>setStrategy({...strategy,quantity:Number(e.target.value)})}/></label>
            <label>Max daily loss <small>account settlement units</small><input type="number" min="0.01" step="0.01" value={strategy.max_daily_loss} onChange={e=>setStrategy({...strategy,max_daily_loss:Number(e.target.value)})}/></label>
            <label>Max trades per day<input type="number" min="1" step="1" value={strategy.max_trades_per_day} onChange={e=>setStrategy({...strategy,max_trades_per_day:Number(e.target.value)})}/></label>
            <label>Max holding time <small>minutes</small><input type="number" min="1" step="1" value={strategy.max_holding_minutes} onChange={e=>setStrategy({...strategy,max_holding_minutes:Number(e.target.value)})}/></label>
            <label>Stop loss <small>% of entry premium</small><input type="number" min="1" max="100" step="1" value={strategy.stop_loss_percent} onChange={e=>setStrategy({...strategy,stop_loss_percent:Number(e.target.value)})}/></label>
            <label>Profit target <small>% of entry premium</small><input type="number" min="1" step="1" value={strategy.profit_target_percent} onChange={e=>setStrategy({...strategy,profit_target_percent:Number(e.target.value)})}/></label>
            <label>Entry condition<select value={strategy.entry_condition} onChange={e=>setStrategy({...strategy,entry_condition:e.target.value})}><option value="manual_signal">Manual signal</option></select></label>
            <label>Exit strategy<select value={strategy.exit_condition} onChange={e=>setStrategy({...strategy,exit_condition:e.target.value})}><option value="target_or_stop">Target or stop</option><option value="statistical">Statistical signal</option></select></label>
            <label>Statistical exit monitoring<small>Paper execution only</small><select value={strategy.exit_strategy_enabled?'on':'off'} onChange={e=>setStrategy({...strategy,exit_strategy_enabled:e.target.value==='on'})}><option value="off">OFF</option><option value="on">ON</option></select></label>
            {strategy.exit_condition==='statistical'&&<>
              <label>Absolute z-score threshold<small>Experimental, unvalidated</small><input type="number" min="0.01" max="20" step="0.1" value={strategy.exit_z_score_threshold} onChange={e=>setStrategy({...strategy,exit_z_score_threshold:Number(e.target.value)})}/></label>
              <label>Volatility ratio threshold<small>5-observation / 60-observation</small><input type="number" min="0.01" max="20" step="0.1" value={strategy.exit_volatility_ratio_threshold} onChange={e=>setStrategy({...strategy,exit_volatility_ratio_threshold:Number(e.target.value)})}/></label>
              <label>Minimum reversal return<small>Decimal return, e.g. 0.001</small><input type="number" min="0" max="1" step="0.001" value={strategy.exit_momentum_reversal_min_return} onChange={e=>setStrategy({...strategy,exit_momentum_reversal_min_return:Number(e.target.value)})}/></label>
              <label>Confirmation observations<small>Distinct valid quote updates</small><input type="number" min="1" max="100" step="1" value={strategy.exit_confirmation_observations} onChange={e=>setStrategy({...strategy,exit_confirmation_observations:Number(e.target.value)})}/></label>
            </>}
            <div className="config-bottom"><span>{strategySaved?<><Check size={13}/> Configuration saved</>:'No live orders can be placed from these settings.'}</span><button className="secondary-btn" type="submit" disabled={savingStrategy}>{savingStrategy?'Saving…':'Save configuration'}</button></div>
          </form>}
        </section>
        <footer><span>Delta BTC Options Terminal <i>·</i> Market data provided by Delta Exchange India</span><span><span className="footer-dot"/> System operational <i>·</i> {new Date().toLocaleTimeString()}</span></footer>
      </section>
    </main>
  </div>;
}

export default App;
