<script>
	/**
	 * Symbol deep-dive — one entity's whole picture: price candles, patterns, AI
	 * score, a quick backtest, fundamentals, options analytics, earnings/news and
	 * data quality.
	 *
	 * Same api.* calls, same on-demand loads and same endpoints as before. Every
	 * chart option is built through $lib/chart-theme.js at option-build time (no
	 * hex values, no hand-written tooltip/grid/axis colours) and the option is
	 * rebuilt when the theme changes. The page is a detail page: PageHeader with the
	 * instrument as the title, a StatCard identity strip, then one SectionCard per
	 * block.
	 */
	import { page } from '$app/state';
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import PatternOverlay from '$lib/components/PatternOverlay.svelte';
	import { fmtMoney, fmtNum, fmtPct, fmtSigned } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Progress } from '$lib/components/ui/progress/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { cn } from '$lib/utils.js';
	import {
		axisDefaults,
		baseOption,
		chartTokens,
		semanticColors,
		tooltipDefaults
	} from '$lib/chart-theme.js';

	const sym = $derived(String(page.params.symbol || '').toUpperCase());

	// The theme can change at runtime; bump a tick so every chart option is rebuilt
	// and re-reads the tokens instead of freezing the colours it saw at load.
	let themeTick = $state(0);

	let loading = $state(true);
	let error = $state('');
	let profile = $state(null);
	let quality = $state(null);
	let quote = $state(null);
	let dates = $state([]);
	let closes = $state([]);
	let candles = $state([]);
	let volumes = $state([]);
	let deskContext = $state(null);
	let deskLoading = $state(true);
	let deskError = $state('');
	let contextSeq = 0;
	const planId = $derived(page.url.searchParams.get('plan'));
	const ideaId = $derived(page.url.searchParams.get('idea'));
	const timeline = $derived((deskContext?.events || []).filter((event) => event.id !== deskContext?.selected?.id));

	async function loadDeskContext(requested, plan, idea) {
		const seq = ++contextSeq;
		deskLoading = true;
		deskError = '';
		deskContext = null;
		try {
			const result = await api.tickerContext(requested, plan, idea);
			if (seq === contextSeq) deskContext = result;
		} catch (e) {
			if (seq === contextSeq) deskError = e.message;
		} finally {
			if (seq === contextSeq) deskLoading = false;
		}
	}

	$effect(() => {
		if (sym) loadDeskContext(sym, planId, ideaId);
	});
	let backtest = $state(null);
	let runningBtest = $state(false);
	let loadingBtest = $state(false);
	let backtestChartRef = $state(null);

	// AI Stock Score (#feature) — {score, momentum, trend, volatility, volume, factors}
	let score = $state(null);

	// Pattern recognition (#12)
	let patternsOn = $state(false);
	let patterns = $state(null);
	let patternsLoading = $state(false);
	let patternsError = $state('');

	// options (#37)
	let expiries = $state([]);
	let selectedExpiry = $state('');
	let optionAnalytics = $state(null);
	let optionsLoading = $state(false);
	let optionError = $state('');

	// options backtest (#40)
	let optBtest = $state(null);
	let optBtestLoading = $state(false);
	let optBtestError = $state('');
	let optStrategy = $state('covered_call');
	const OPT_STRATEGIES = [
		{ name: 'covered_call', label: 'Covered call' },
		{ name: 'cash_secured_put', label: 'Cash-secured put' },
		{ name: 'bull_call_spread', label: 'Bull call spread' },
		{ name: 'iron_condor', label: 'Iron condor' }
	];
	let optTenor = $state(30);
	let optDelta = $state(0.3);
	let optAlloc = $state(10);

	// options scenario (#41)
	let optScenario = $state(null);
	let optScenarioLoading = $state(false);
	let optScenarioError = $state('');
	let scenKind = $state('call');
	let scenStrike = $state(0);
	let scenSide = $state('long');
	let scenDte = $state(30);

	// Earnings & News AI (#3)
	let newsItems = $state([]);
	let newsLoading = $state(false);
	let newsError = $state('');
	let earnSummary = $state(null);
	let summarizing = $state(false);
	let newsSentiment = $state(null);
	let sentimentLoading = $state(false);

	async function loadNews() {
		const seq = ++newsSeq;
		const requested = sym;
		newsLoading = true;
		newsError = '';
		try {
			const res = await fetch(`/api/earnings/${encodeURIComponent(requested)}/news/raw?limit=10`);
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			const body = await res.json();
			if (seq !== newsSeq || sym !== requested) return;
			newsItems = Array.isArray(body) ? body : body?.news || [];
			if (body?.note && !newsItems.length) newsError = body.note;
		} catch (e) {
			if (seq === newsSeq) {
				newsError = e.message;
				newsItems = [];
			}
		} finally {
			if (seq === newsSeq) newsLoading = false;
		}
	}

	async function summarizeEarnings() {
		summarizing = true;
		earnSummary = null;
		try {
			const res = await fetch(`/api/earnings/${encodeURIComponent(sym)}/summary`);
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			earnSummary = await res.json();
		} catch (e) {
			earnSummary = { note: `Could not load summary: ${e.message}` };
		} finally {
			summarizing = false;
		}
	}

	async function analyzeSentiment() {
		sentimentLoading = true;
		newsSentiment = null;
		try {
			const res = await fetch(`/api/earnings/${encodeURIComponent(sym)}/news`);
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			newsSentiment = await res.json();
		} catch (e) {
			newsSentiment = { note: `Could not load sentiment: ${e.message}` };
		} finally {
			sentimentLoading = false;
		}
	}

	/** Sentiment label → StatusBadge tone. */
	function sentimentTone(v) {
		if (v === 'positive') return 'gain';
		if (v === 'negative') return 'loss';
		return 'muted';
	}

	async function runScenario() {
		optScenarioLoading = true;
		optScenario = null;
		optScenarioError = '';
		try {
			const K = scenStrike || quote?.price || 0;
			optScenario = await api.options.scenario({
				spot: quote?.price ?? 0,
				days_to_expiry: scenDte,
				legs: [{ option_type: scenKind, strike: K, side: scenSide, qty: 1 }]
			});
		} catch (e) {
			optScenarioError = e.message;
		} finally {
			optScenarioLoading = false;
		}
	}

	// Payoff diagram — colours read from the tokens when the option is built.
	const optScenarioOption = $derived.by(() => {
		themeTick;
		if (!optScenario) return {};
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			legend: { data: ['Expiry P&L', 'Today P&L'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 56, right: 16, top: 36, bottom: 30, containLabel: true },
			xAxis: { type: 'category', data: optScenario.grid, ...axisDefaults(t) },
			yAxis: { type: 'value', ...axisDefaults(t) },
			series: [
				{
					name: 'Expiry P&L',
					type: 'line',
					data: optScenario.payoff_at_expiry_per_contract,
					showSymbol: false,
					lineStyle: { width: 2, color: t.series[0] },
					itemStyle: { color: t.series[0] },
					areaStyle: { color: t.series[0], opacity: 0.1 }
				},
				{
					name: 'Today P&L',
					type: 'line',
					data: optScenario.pl_today_per_contract,
					showSymbol: false,
					lineStyle: { width: 1.4, color: t.series[1] },
					itemStyle: { color: t.series[1] }
				}
			],
			markLine: {
				silent: true,
				data: [
					{
						xAxis: optScenario.spot,
						label: { formatter: 'spot', color: t.axis },
						lineStyle: { color: t.warn, type: 'dashed' }
					}
				]
			}
		};
	});

	async function runOptBacktest() {
		optBtestLoading = true;
		optBtest = null;
		optBtestError = '';
		try {
			optBtest = await api.options.backtest({
				symbol: sym,
				strategy: optStrategy,
				tenor_dte: optTenor,
				target_delta: optDelta,
				allocation_pct: optAlloc,
				capital: 100000
			});
		} catch (e) {
			optBtestError = e.message;
		} finally {
			optBtestLoading = false;
		}
	}

	const optBtestOption = $derived.by(() => {
		themeTick;
		if (!optBtest) return {};
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			grid: { left: 64, right: 16, top: 16, bottom: 30, containLabel: true },
			xAxis: { type: 'category', data: optBtest.equity_curve.map((p) => p.date), ...axisDefaults(t) },
			yAxis: { type: 'value', scale: true, ...axisDefaults(t) },
			series: [
				{
					name: 'Equity',
					type: 'line',
					data: optBtest.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 1.8, color: t.series[0] },
					itemStyle: { color: t.series[0] },
					areaStyle: { color: t.series[0], opacity: 0.12 }
				}
			]
		};
	});

	async function loadOptions() {
		const requested = sym;
		if (!expiries.length) {
			try {
				const e = await api.options.expiries(requested);
				if (sym !== requested) return;
				expiries = e.expiries || [];
				if (expiries.length) selectedExpiry = expiries[0];
			} catch {
				if (sym === requested) expiries = [];
				return;
			}
		}
		if (!selectedExpiry) return;
		optionsLoading = true;
		optionError = '';
		try {
			const analytics = await api.options.analytics(requested, selectedExpiry, quote?.price ?? null);
			if (sym === requested) optionAnalytics = analytics;
		} catch (e) {
			if (sym === requested) {
				optionError = e.message;
				optionAnalytics = null;
			}
		} finally {
			if (sym === requested) optionsLoading = false;
		}
		loadIvHistory();
	}

	let ivRank = $state(null);
	let term = $state(null);
	let snapshotting = $state(false);

	async function loadIvHistory() {
		try {
			const [r, t] = await Promise.all([api.options.ivRank(sym), api.options.termStructure(sym)]);
			ivRank = r;
			term = t;
		} catch {
			ivRank = null;
			term = null;
		}
	}

	async function snapshotNow() {
		snapshotting = true;
		try {
			await api.options.snapshot(sym);
			await loadIvHistory();
		} catch {
			/* ignore */
		}
		snapshotting = false;
	}

	function onExpiryChange() {
		optionAnalytics = null;
		loadOptions();
	}

	const ivSmileOption = $derived.by(() => {
		themeTick;
		if (!optionAnalytics) return {};
		const t = chartTokens();
		const callStrikes = Object.entries(optionAnalytics.iv_by_strike_calls).sort((a, b) => a[0] - b[0]);
		const putStrikes = Object.entries(optionAnalytics.iv_by_strike_puts).sort((a, b) => a[0] - b[0]);
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			legend: { data: ['Calls IV', 'Puts IV'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 48, right: 16, top: 36, bottom: 30, containLabel: true },
			xAxis: { type: 'category', data: callStrikes.map(([k]) => k), ...axisDefaults(t) },
			yAxis: { type: 'value', scale: true, ...axisDefaults(t) },
			series: [
				{
					name: 'Calls IV',
					type: 'line',
					data: callStrikes.map(([, v]) => v),
					showSymbol: false,
					lineStyle: { width: 1.6, color: t.series[0] },
					itemStyle: { color: t.series[0] }
				},
				{
					name: 'Puts IV',
					type: 'line',
					data: putStrikes.map(([, v]) => v),
					showSymbol: false,
					lineStyle: { width: 1.6, color: t.loss },
					itemStyle: { color: t.loss }
				}
			]
		};
	});

	function exportChartPng(chartRef, name) {
		const c = chartRef?.getChart?.();
		if (!c) return;
		const url = c.getDataURL({ pixelRatio: 2, backgroundColor: chartTokens().tooltipBg });
		const a = document.createElement('a');
		a.href = url;
		a.download = `${name || 'axiom-chart'}.png`;
		document.body.appendChild(a);
		a.click();
		a.remove();
	}

	// A SvelteKit dynamic route reuses this component when only the symbol changes
	// (/dive/AAPL -> /dive/MSFT). The old onMount-only load left AAPL's chart under
	// the MSFT title. The effect keys on the derived symbol and resets the old state first.
	let lastSymbol = '';
	let loadSeq = 0;
	let newsSeq = 0;

	$effect(() => {
		const wanted = sym;
		if (!wanted || wanted === lastSymbol) return;
		lastSymbol = wanted;
		profile = null;
		quality = null;
		quote = null;
		dates = [];
		closes = [];
		candles = [];
		volumes = [];
		score = null;
		patterns = null;
		patternsOn = false;
		expiries = [];
		selectedExpiry = '';
		optionAnalytics = null;
		newsItems = [];
		earnSummary = null;
		load();
		loadNews();
	});

	onMount(() => {
		const mo = new MutationObserver(() => (themeTick = themeTick + 1));
		mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'data-base'] });
		return () => mo.disconnect();
	});

	async function load() {
		const seq = ++loadSeq;
		const requested = sym;
		loading = true;
		error = '';
		try {
			const [d, p, q] = await Promise.all([
				api.data(requested, { limit: 100000 }),
				api.profile(requested),
				api.dataQuality(requested)
			]);
			if (seq !== loadSeq || sym !== requested) return;
			const rows = d.data || [];
			dates = rows.map((x) => x.t);
			closes = rows.map((x) => x.c);
			candles = rows.map((x) => [x.o, x.c, x.l, x.h]);
			volumes = rows.map((x) => x.v);
			profile = p;
			quality = q;
			try {
				const qq = await api.quotes([requested]);
				if (seq !== loadSeq || sym !== requested) return;
				quote = qq.quotes?.[0] || null;
			} catch {
				quote = null;
			}
			loadScore();
			loadOptions();
		} catch (e) {
			if (seq === loadSeq) error = e.message;
		} finally {
			if (seq === loadSeq) loading = false;
		}
	}

	const quoteUp = $derived(quote?.change != null ? quote.change >= 0 : quote?.change_pct != null ? quote.change_pct >= 0 : true);

	async function loadScore() {
		const requested = sym;
		try {
			const res = await fetch(`/api/scores?symbols=${encodeURIComponent(requested)}`);
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			const body = await res.json();
			if (sym !== requested) return;
			score = body.scores?.[requested] || null;
		} catch {
			if (sym === requested) score = null;
		}
	}

	// Pattern recognition (#12) — detect on-demand so the page stays light.
	async function loadPatterns() {
		patternsLoading = true;
		patternsError = '';
		try {
			patterns = await api.patterns(sym, { timeframes: '1d,1w' });
		} catch (e) {
			patternsError = e.message;
			patterns = null;
		} finally {
			patternsLoading = false;
		}
	}

	function togglePatterns() {
		patternsOn = !patternsOn;
		if (patternsOn && !patterns && !patternsLoading) loadPatterns();
	}

	function patternSummary(det) {
		const items = [];
		for (const tl of det?.trendlines || []) {
			items.push(`${tl.kind === 'support' ? 'Support' : 'Resistance'} trendline, ${tl.touches} touches`);
		}
		for (const hs of det?.patterns?.head_shoulders || []) {
			const kind = hs.inverse ? 'Inverse H&S' : 'H&S';
			items.push(`${kind} ${hs.status} (neckline ${fmtNum(hs.neckline_price, 2)})`);
		}
		for (const f of det?.patterns?.flags || []) {
			const dir = f.direction === 'bull' ? 'Bull' : 'Bear';
			items.push(`${dir} flag, pole ${fmtPct(f.pole_pct / 100)}`);
		}
		return items;
	}

	/** Bull/bear structure alignment → StatusBadge tone. */
	function alignmentTone(dir) {
		return dir === 'bull' ? 'gain' : 'loss';
	}

	/** Composite score (1-99) → StatusBadge tone (green means favourable). */
	function scoreTone(v) {
		if (v == null) return 'muted';
		if (v >= 70 || v >= 55) return 'gain';
		if (v >= 45) return 'muted';
		if (v >= 31) return 'warn';
		return 'loss';
	}

	function scoreLabel(v) {
		if (v == null) return 'No data';
		if (v >= 70) return 'Strong';
		if (v >= 55) return 'Favorable';
		if (v >= 45) return 'Neutral';
		if (v >= 31) return 'Cautious';
		return 'Weak';
	}

	const SCORE_FACTORS = [
		['momentum', 'Momentum (20d/60d return)'],
		['trend', 'Trend (SMA20/50 position)'],
		['volatility', 'Volatility (risk-adjusted)'],
		['volume', 'Volume (accumulation)']
	];

	async function runQuickBacktest() {
		loadingBtest = true;
		backtest = null;
		try {
			backtest = await api.backtest({
				symbol: sym,
				strategy: 'sma_cross',
				strategy_params: { short: 20, long: 50, reversal: false },
				start: quality?.start || '2000-01-01',
				end: quality?.end || '2026-12-31',
				initial_capital: 100000,
				commission_pct: 0.001,
				slippage_bps: 1
			});
		} catch (e) {
			error = e.message;
		} finally {
			loadingBtest = false;
		}
	}

	// Candles: up/down colour is semantic (gain/loss), not "series 1".
	const chartOption = $derived.by(() => {
		themeTick;
		const t = chartTokens();
		const sem = semanticColors();
		const selected = deskContext?.selected;
		const selectedDay = dates.includes(selected?.date) ? selected.date : selected?.bar_date;
		const selectedIndex = dates.indexOf(selectedDay);
		const zoom = selectedIndex >= 0 ? {
			startValue: dates[Math.max(0, selectedIndex - 25)],
			endValue: dates[Math.min(dates.length - 1, selectedIndex + 25)]
		} : {};
		const datedEvents = new Set((deskContext?.events || []).flatMap((event) => [event.date, event.bar_date]));
		if (selectedDay) datedEvents.add(selectedDay);
		return {
			...baseOption(),
			axisPointer: { link: [{ xAxisIndex: 'all' }] },
			tooltip: {
				trigger: 'axis',
				...tooltipDefaults(t),
				formatter: (ps) => {
					if (!ps?.length) return '';
					const k = ps.find((p) => p.seriesType === 'candlestick')?.data;
					const volume = ps.find((p) => p.seriesName === 'Volume')?.data;
					const details = Number.isFinite(volume) ? `<br/>Volume ${fmtNum(volume, 0)}` : '';
					if (!Array.isArray(k)) return `${ps[0].axisValue}${details}`;
					const [o, c, l, h] = k;
					return `${ps[0].axisValue}<br/>O ${Number(o).toFixed(2)} &nbsp; C ${Number(c).toFixed(2)}<br/>L ${Number(l).toFixed(2)} &nbsp; H ${Number(h).toFixed(2)}${details}`;
				}
			},
			grid: [
				{ left: 70, right: 16, top: 16, bottom: 115 },
				{ left: 70, right: 16, height: 60, bottom: 46 }
			],
			xAxis: [
				{ type: 'category', data: dates, ...axisDefaults(t), axisLabel: { show: false } },
				{ type: 'category', gridIndex: 1, data: dates, ...axisDefaults(t) }
			],
			yAxis: [
				{ type: 'value', scale: true, ...axisDefaults(t) },
				{ type: 'value', gridIndex: 1, ...axisDefaults(t), axisLabel: { color: t.axis, formatter: (v) => fmtNum(v / 1000000, 1) + 'M' } }
			],
			dataZoom: [
				{ type: 'inside', xAxisIndex: [0, 1], filterMode: 'weakFilter', ...zoom },
				{
					type: 'slider',
					xAxisIndex: [0, 1],
					filterMode: 'weakFilter',
					...zoom,
					height: 18,
					bottom: 2,
					borderColor: t.grid,
					backgroundColor: t.tooltipBg,
					textStyle: { color: t.axis }
				}
			],
			series: [
				{
					name: sym,
					type: 'candlestick',
					data: candles,
					markLine: {
						silent: true,
						symbol: 'none',
						label: { show: false },
						data: dates.filter((day) => datedEvents.has(day)).map((day) => ({
							xAxis: day, lineStyle: { color: day === selectedDay ? t.series[0] : t.axis, type: 'dashed' }
						}))
					},
					itemStyle: { color: sem.gain, color0: sem.loss, borderColor: sem.gain, borderColor0: sem.loss }
				},
				{ name: 'Volume', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, data: volumes, itemStyle: { color: t.series[0], opacity: 0.55 } }
			]
		};
	});

	const equityOption = $derived.by(() => {
		themeTick;
		if (!backtest) return {};
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			grid: { left: 64, right: 16, top: 16, bottom: 30, containLabel: true },
			xAxis: { type: 'category', data: backtest.equity_curve.map((p) => p.date), ...axisDefaults(t) },
			yAxis: { type: 'value', scale: true, ...axisDefaults(t) },
			series: [
				{
					name: 'Equity',
					type: 'line',
					data: backtest.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 1.8, color: t.series[0] },
					itemStyle: { color: t.series[0] },
					areaStyle: { color: t.series[0], opacity: 0.15 }
				}
			]
		};
	});

	const BACKTEST_METRICS = [
		['final_equity', 'Equity', (v) => fmtMoney(v)],
		['total_return', 'Total return', (v) => fmtPct(v)],
		['cagr', 'CAGR', (v) => fmtPct(v)],
		['sharpe', 'Sharpe', (v) => fmtNum(v, 2)],
		['max_drawdown', 'Max DD', (v) => fmtPct(v)],
		['var_95', '95% VaR', (v) => fmtPct(v)],
		['cvar_95', 'CVaR', (v) => fmtPct(v)],
		['win_rate', 'Win rate', (v) => fmtPct(v)]
	];

	const FUND_DISPLAY = [
		['trailing_pe', 'P/E (trailing)'], ['forward_pe', 'P/E (forward)'], ['trailing_eps', 'EPS (trailing)'],
		['forward_eps', 'EPS (forward)'], ['revenue', 'Revenue'], ['revenue_growth', 'Revenue growth'],
		['earnings_growth', 'Earnings growth'], ['dividend_yield', 'Dividend yield'], ['price_to_book', 'P/B'],
		['beta', 'Beta'], ['market_cap', 'Market cap'], ['shares_outstanding', 'Shares outstanding'],
		['book_value', 'Book value'], ['debt_to_equity', 'Debt/Equity'], ['return_on_equity', 'ROE'],
		['total_cash', 'Total cash'], ['total_debt', 'Total debt'], ['week_52_high', '52w high'], ['week_52_low', '52w low']
	];

	const FUND_MONEY = ['revenue', 'market_cap', 'total_cash', 'total_debt', 'shares_outstanding', 'enterprise_value'];
	const FUND_3DP = ['beta', 'dividend_yield', 'revenue_growth', 'earnings_growth', 'return_on_equity', 'debt_to_equity'];

	function fmtFundamental(k, v) {
		if (FUND_MONEY.includes(k)) return fmtMoney(v);
		return fmtNum(v, FUND_3DP.includes(k) ? 3 : 2);
	}
</script>

<PageHeader title={profile?.name || sym} description="Deep dive — price, patterns, score, backtest, options and news for one instrument.">
	{#snippet actions()}
		<Button variant="outline" size="sm" href={`/stock-research?symbol=${encodeURIComponent(sym)}`}>Stock Research</Button>
		<Button variant="secondary" size="sm" onclick={load} disabled={loading}>↻ Refresh</Button>
	{/snippet}

	<div class="flex flex-wrap items-center gap-3">
		<span class="tnum font-mono text-xl font-semibold">
			{quote?.price != null ? fmtMoney(quote.price, 2) : '—'}
		</span>
		{#if quote?.change != null || quote?.change_pct != null}
			<StatusBadge tone={quoteUp ? 'gain' : 'loss'} class="tnum font-mono">
				{quoteUp ? '▲' : '▼'}
				{#if quote.change != null} {fmtSigned(quote.change, 2)}{/if}
				{#if quote.change_pct != null} ({fmtSigned(quote.change_pct * 100, 2)}%){/if}
			</StatusBadge>
		{/if}
		<StatusBadge tone="info" class="font-mono">{sym}</StatusBadge>
		{#if profile && !profile.error}
			{#if profile.sector}<StatusBadge tone="muted">{profile.sector}</StatusBadge>{/if}
			{#if profile.industry}<StatusBadge tone="muted">{profile.industry}</StatusBadge>{/if}
			{#if profile.country}<StatusBadge tone="muted">{profile.country}</StatusBadge>{/if}
			{#if profile.exchange}<StatusBadge tone="muted">{profile.exchange}</StatusBadge>{/if}
			{#if profile.currency}<StatusBadge tone="muted">{profile.currency}</StatusBadge>{/if}
		{/if}
		{#if score && score.score != null}
			<StatusBadge tone={scoreTone(score.score)}>AI score {score.score} · {scoreLabel(score.score)}</StatusBadge>
		{/if}
		{#if quality}
			<StatusBadge tone={quality.coverage_pct >= 97 ? 'gain' : 'warn'}>
				{fmtNum(quality.coverage_pct, 1)}% coverage
			</StatusBadge>
		{/if}
	</div>
</PageHeader>

<div class="space-y-6">
	<SectionCard title="Desk decision timeline" description="Saved decisions, thesis notes and catalysts. Dashed lines mark matching dates on the price chart.">
		<AsyncState loading={deskLoading} error={deskError} retry={() => loadDeskContext(sym, planId, ideaId)} rows={2}>
			{#snippet decision(event)}
				<div class="space-y-2">
					<div class="flex flex-wrap items-center gap-2">
						<StatusBadge tone={event.refusal ? 'warn' : 'info'}>{event.refusal ? 'Refused' : event.action.replaceAll('_', ' ')}</StatusBadge>
						<span class="text-xs text-muted-foreground">{event.date || 'Date unavailable'} · {event.account_mode} · {event.source}</span>
					</div>
					{#if event.thesis}<p class="whitespace-pre-line break-words text-sm">{event.thesis}</p>{/if}
					{#if event.refusal}<p class="break-words text-sm text-warn">{event.refusal}</p>{/if}
					{#if event.invalidation}<p class="break-words text-sm"><strong>Invalidation</strong> · {event.invalidation}</p>{/if}
					<div class="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground">
						{#if event.setup}<span>{event.setup.replaceAll('_', ' ')}</span>{/if}
						{#if event.bar_date}<span>Evidence bars through {event.bar_date}</span>{/if}
						{#if event.earnings_in_days != null}<span>Earnings in {event.earnings_in_days} days at screening</span>{/if}
						{#if event.entry != null}<span>Entry {fmtMoney(event.entry, 2)}</span>{/if}
						{#if event.stop != null}<span>Stop {fmtMoney(event.stop, 2)}</span>{/if}
						{#if event.target != null}<span>Target {fmtMoney(event.target, 2)}</span>{/if}
					</div>
					<div class="flex flex-wrap gap-2">
						<Button size="sm" variant="outline" href={`/plans/${encodeURIComponent(event.plan_id)}`}>Open plan</Button>
						{#if event.session_id}
							<Button size="sm" variant="ghost" href={`/research?session=${encodeURIComponent(event.session_id)}`}>Research evidence</Button>
						{/if}
					</div>
				</div>
			{/snippet}
			{#if deskContext?.selected}
				<div class="mb-4 rounded-md border border-primary/40 bg-muted/40 p-3" aria-label="Selected desk decision">
					{@render decision(deskContext.selected)}
				</div>
			{:else if planId}
				<p class="mb-4 text-sm text-warn" role="status">The requested decision is unavailable for this ticker.</p>
			{/if}
			{#if timeline.length}
				<ol class="divide-y divide-border">
					{#each timeline as event (event.id)}
						<li class="py-3 first:pt-0 last:pb-0">
							{#if event.kind === 'decision'}
								{@render decision(event)}
							{:else}
								<div class="space-y-2">
									<div class="flex flex-wrap items-center gap-2">
										<StatusBadge tone="muted">{event.baseline ? 'Memo baseline' : `Memo revision ${event.revision}`}</StatusBadge>
										<span class="text-xs text-muted-foreground">{event.saved_at ? event.saved_at.slice(0, 16) : 'Date unavailable'} · {event.status}</span>
									</div>
									{#if event.thesis}<p class="whitespace-pre-line break-words text-sm">{event.thesis}</p>{/if}
									{#if event.catalysts}<p class="whitespace-pre-line break-words text-sm"><strong>Catalyst notes</strong> · {event.catalysts}</p>{/if}
									<Button size="sm" variant="outline" href={`/memos?focus=${encodeURIComponent(event.memo_id)}`}>Open current memo</Button>
								</div>
							{/if}
						</li>
					{/each}
				</ol>
			{:else if !deskContext?.selected && !planId}
				<p class="text-sm text-muted-foreground">No recent saved decisions or thesis memos for {sym}.</p>
			{/if}
		</AsyncState>
	</SectionCard>
	<AsyncState
		{loading}
		{error}
		isEmpty={!dates.length}
		rows={5}
		retry={load}
		emptyTitle="No cached data for {sym}"
		emptyDescription="Add it on the Market Data page first."
	>
		{#snippet empty()}
			<EmptyState
				title="No cached data for {sym}"
				description="Add this symbol on the Market Data page first, then come back."
			/>
		{/snippet}

		<div class="space-y-6">
			<!-- Candles + patterns -->
			<SectionCard
				title="{sym} — daily candles"
				description={quality ? `${fmtNum(quality.rows, 0)} daily bars · ${quality.start} → ${quality.end} · ${fmtNum(quality.coverage_pct, 1)}% coverage` : ''}
			>
				{#snippet actions()}
					<Button variant={patternsOn ? 'default' : 'secondary'} size="sm" onclick={togglePatterns} disabled={patternsLoading}>
						{patternsOn ? 'Hide patterns' : patternsLoading ? 'Detecting…' : 'Detect patterns'}
					</Button>
				{/snippet}

				<PatternOverlay option={chartOption} patterns={patternsOn ? patterns : null} dates={dates} height="440px" />

				{#if patternsOn}
					<div class="mt-3">
						{#if patternsLoading}
							<p class="text-xs text-muted-foreground">Detecting swings, trendlines, head &amp; shoulders and flags…</p>
						{:else if patternsError}
							<EmptyState title="Pattern detection failed" description={patternsError}>
								{#snippet action()}
									<Button variant="secondary" size="sm" onclick={loadPatterns}>Retry</Button>
								{/snippet}
							</EmptyState>
						{:else if !patterns || !Object.keys(patterns.by_tf || {}).length}
							<p class="text-xs text-muted-foreground">{patterns?.note || 'No structure detected.'}</p>
						{:else}
							<div class="space-y-3">
								{#if (patterns.alignments || []).length}
									<div class="flex flex-wrap gap-2">
										{#each patterns.alignments as a (a.label)}
											<StatusBadge tone={alignmentTone(a.direction)}>
												{a.direction === 'bull' ? '▲' : '▼'} {a.label} · {a.strength}
											</StatusBadge>
										{/each}
									</div>
								{/if}
								{#each Object.entries(patterns.by_tf) as [tf, det] (tf)}
									<div>
										<div class="mb-1 text-xs font-semibold text-muted-foreground">
											{tf.toUpperCase()} — {det.swings?.length || 0} swings
										</div>
										{#if patternSummary(det).length}
											<ul class="list-disc pl-5 text-xs leading-relaxed">
												{#each patternSummary(det) as s (s)}
													<li>{s}</li>
												{/each}
											</ul>
										{:else}
											<p class="text-xs text-muted-foreground">No pattern detections.</p>
										{/if}
									</div>
								{/each}
							</div>
						{/if}
					</div>
				{/if}
			</SectionCard>

			<!-- AI score -->
			<SectionCard title="AI Score" description="Kavout-Kai-style composite (1-99)">
				{#if score && score.score != null}
					<div class="flex flex-wrap items-start gap-6">
						<StatCard
							label="AI score"
							value={score.score}
							sub={scoreLabel(score.score)}
							tone={scoreTone(score.score) === 'gain' ? 'gain' : scoreTone(score.score) === 'loss' ? 'loss' : scoreTone(score.score) === 'warn' ? 'warn' : 'neutral'}
						/>
						<div class="flex min-w-[260px] flex-1 flex-col gap-2.5">
							{#each SCORE_FACTORS as [k, label] (k)}
								<div>
									<div class="mb-1 flex justify-between text-xs">
										<span class="text-muted-foreground">{label}</span>
										<span class="tnum">{score[k] == null ? '—' : Math.round(score[k])}</span>
									</div>
									<Progress value={score[k] == null ? 0 : Math.min(Math.max(score[k], 0), 100)} />
								</div>
							{/each}
							{#if score.factors?.ann_vol != null}
								<p class="tnum text-xs text-muted-foreground">
									20d ann. vol {fmtPct(score.factors.ann_vol)} · 60d vol ratio {score.factors.vol_ratio == null
										? '—'
										: fmtNum(score.factors.vol_ratio, 2)}
								</p>
							{/if}
						</div>
					</div>
				{:else}
					<EmptyState
						title="No score for {sym}"
						description="Scoring needs at least 61 daily bars in the local cache."
					/>
				{/if}
			</SectionCard>

			<!-- Quick backtest -->
			<SectionCard
				title="Quick backtest — SMA cross (20/50)"
				description="Range: {quality?.start ?? '2000-01-01'} → {quality?.end ?? '2026-12-31'}, $100k fixed-fraction"
			>
				{#snippet actions()}
					<div class="flex items-center gap-2">
						{#if backtest}
							<Button variant="secondary" size="sm" onclick={() => exportChartPng(backtestChartRef, `${sym}-quick-backtest`)} title="Export chart as PNG">
								Export PNG
							</Button>
						{/if}
						<Button size="sm" onclick={runQuickBacktest} disabled={loadingBtest}>
							{loadingBtest ? 'Running…' : 'Run quick backtest'}
						</Button>
					</div>
				{/snippet}

				{#if backtest}
					<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
						{#each BACKTEST_METRICS as c (c[0])}
							<StatCard
								label={c[1]}
								value={c[2](backtest.metrics[c[0]])}
								tone={c[0] === 'max_drawdown' ? 'loss' : c[0] === 'total_return' || c[0] === 'cagr' ? (backtest.metrics[c[0]] >= 0 ? 'gain' : 'loss') : 'neutral'}
							/>
						{/each}
					</div>
					<div class="mt-4">
						<Chart bind:this={backtestChartRef} option={equityOption} height="300px" />
					</div>
				{:else}
					<EmptyState
						title="No backtest run yet"
						description="Run the 20/50 SMA cross over this symbol's full cached history."
					/>
				{/if}
			</SectionCard>

			<!-- Fundamentals -->
			{#if profile && !profile.error}
				<SectionCard title="Fundamentals">
					<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
						{#each FUND_DISPLAY as [k, label] (k)}
							{#if profile[k] != null}
								<StatCard label={label} value={fmtFundamental(k, profile[k])} />
							{/if}
						{/each}
					</div>
				</SectionCard>
			{/if}

			<!-- Options -->
			{#if optionAnalytics || optionsLoading || optionError || expiries.length}
				<SectionCard title="Options — IV analytics">
					{#snippet actions()}
						<div class="flex flex-wrap items-center gap-2">
							{#if expiries.length}
								<Label for="dive-expiry" class="text-xs text-muted-foreground">Expiry</Label>
								<select
									id="dive-expiry"
									bind:value={selectedExpiry}
									onchange={onExpiryChange}
									class="h-8 min-w-[150px] rounded-lg border border-input bg-transparent px-2 text-sm text-foreground outline-none focus-visible:border-ring"
								>
									{#each expiries as e (e)}
										<option value={e}>{e}</option>
									{/each}
								</select>
							{/if}
							<Button variant="secondary" size="sm" onclick={loadOptions} disabled={optionsLoading} aria-label="Refresh option analytics" title="Refresh">
								↻
							</Button>
							<Button size="sm" onclick={snapshotNow} disabled={snapshotting} title="Persist today's IV snapshot for IV rank / term structure">
								{snapshotting ? 'Snapshotting…' : 'Snapshot'}
							</Button>
						</div>
					{/snippet}

					{#if ivRank && !ivRank.error}
						<div class="mb-3 flex flex-wrap items-center gap-3 text-xs">
							<StatusBadge tone={ivRank.iv_rank >= 0.8 ? 'warn' : ivRank.iv_rank <= 0.2 ? 'gain' : 'muted'}>
								IV rank {ivRank.iv_rank} ({ivRank.verdict})
							</StatusBadge>
							<span class="tnum text-muted-foreground">
								current ATM {ivRank.current_atm_iv != null ? fmtPct(ivRank.current_atm_iv) : '—'} · 10th {ivRank.p10 != null
									? fmtPct(ivRank.p10)
									: '—'} · 50th {ivRank.p50 != null ? fmtPct(ivRank.p50) : '—'} · 90th {ivRank.p90 != null
									? fmtPct(ivRank.p90)
									: '—'}
							</span>
							{#if term && !term.error && term.term?.length}
								<StatusBadge tone="muted">{term.shape}</StatusBadge>
								<span class="tnum text-muted-foreground">
									term {term.term.map((t) => `${t.expiry}: ${fmtPct(t.atm_iv)}`).join(' · ')}
								</span>
							{/if}
						</div>
					{:else if ivRank && ivRank.error}
						<p class="mb-3 text-xs text-muted-foreground">
							No IV history yet — click <b>Snapshot</b> daily to build IV rank &amp; term structure.
						</p>
					{/if}

					{#if optionError}
						<EmptyState title="Couldn't load option analytics" description={optionError}>
							{#snippet action()}
								<Button variant="secondary" size="sm" onclick={loadOptions}>Retry</Button>
							{/snippet}
						</EmptyState>
					{:else if optionsLoading && !optionAnalytics}
						<p class="text-xs text-muted-foreground">Loading option analytics…</p>
					{:else if !expiries.length}
						<EmptyState
							title="No options chain for {sym}"
							description="No expiry data was returned for this symbol. Try again, or snapshot a new chain."
						>
							{#snippet action()}
								<Button variant="secondary" size="sm" onclick={loadOptions}>↻ Retry</Button>
							{/snippet}
						</EmptyState>
					{:else if optionAnalytics}
						<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard
								label="P/C ratio (OI)"
								value={optionAnalytics.put_call_ratio_oi != null ? fmtNum(optionAnalytics.put_call_ratio_oi, 2) : '—'}
								sub="vol {optionAnalytics.put_call_ratio_volume != null ? fmtNum(optionAnalytics.put_call_ratio_volume, 2) : '—'}"
							/>
							<StatCard
								label="Max pain"
								value={optionAnalytics.max_pain != null ? fmtMoney(optionAnalytics.max_pain, 2) : '—'}
								sub="spot {quote?.price != null ? fmtMoney(quote.price, 2) : '—'}"
							/>
							<StatCard
								label="ATM IV"
								value={optionAnalytics.atm_iv != null ? fmtPct(optionAnalytics.atm_iv) : '—'}
								sub="range {optionAnalytics.iv_min != null ? fmtPct(optionAnalytics.iv_min) : '—'} – {optionAnalytics.iv_max != null
									? fmtPct(optionAnalytics.iv_max)
									: '—'}"
							/>
							<StatCard
								label="Contracts"
								value="{optionAnalytics.n_calls}C / {optionAnalytics.n_puts}P"
								sub="expiry {optionAnalytics.expiry}"
							/>
						</div>
						<div class="mt-4">
							<Chart option={ivSmileOption} height="240px" />
						</div>
					{/if}
				</SectionCard>
			{/if}

			<!-- Options strategy backtest + scenario -->
			<SectionCard title="Options strategy backtest" description="Synthetic IV surface from OHLCV">
				<div class="flex flex-wrap items-end gap-3">
					<div class="flex flex-col gap-1.5">
						<Label for="opt-strategy" class="text-xs text-muted-foreground">Strategy</Label>
						<select
							id="opt-strategy"
							bind:value={optStrategy}
							class="h-8 w-[170px] rounded-lg border border-input bg-transparent px-2 text-sm text-foreground outline-none focus-visible:border-ring"
						>
							{#each OPT_STRATEGIES as s (s.name)}
								<option value={s.name}>{s.label}</option>
							{/each}
						</select>
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="opt-dte" class="text-xs text-muted-foreground">DTE</Label>
						<Input id="opt-dte" type="number" bind:value={optTenor} min="7" max="180" class="w-[90px]" />
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="opt-delta" class="text-xs text-muted-foreground">Delta</Label>
						<Input id="opt-delta" type="number" step="0.05" bind:value={optDelta} min="0.1" max="0.5" class="w-[90px]" />
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="opt-alloc" class="text-xs text-muted-foreground">Alloc %</Label>
						<Input id="opt-alloc" type="number" bind:value={optAlloc} min="1" max="100" class="w-[90px]" />
					</div>
					<Button onclick={runOptBacktest} disabled={optBtestLoading}>
						{optBtestLoading ? 'Backtesting…' : 'Backtest'}
					</Button>
				</div>

				{#if optBtestError}
					<p class="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
						{optBtestError}
					</p>
				{/if}

				{#if optBtest}
					<div class="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
						<StatCard
							label="Return"
							value={fmtPct(optBtest.metrics.total_return)}
							sub="{optBtest.n_trades} trades"
							tone={optBtest.metrics.total_return >= 0 ? 'gain' : 'loss'}
						/>
						<StatCard
							label="Win rate"
							value={fmtPct(optBtest.metrics.win_rate)}
							sub="profit factor {fmtNum(optBtest.metrics.profit_factor, 2)}"
						/>
						<StatCard
							label="Avg R"
							value={fmtNum(optBtest.metrics.avg_r, 2)}
							sub="avg win {fmtMoney(optBtest.metrics.avg_win)}"
						/>
						<StatCard
							label="Final equity"
							value={fmtMoney(optBtest.metrics.final_equity)}
							sub="worst {fmtMoney(optBtest.metrics.worst_trade)}"
						/>
					</div>
					<div class="mt-4">
						<Chart option={optBtestOption} height="260px" />
					</div>
				{:else if optBtestLoading}
					<p class="mt-3 text-xs text-muted-foreground">Running options backtest…</p>
				{/if}

				<h3 class="mt-6 mb-2 text-sm font-semibold">Options scenario — payoff diagram</h3>
				<div class="flex flex-wrap items-end gap-3">
					<div class="flex flex-col gap-1.5">
						<Label for="scen-kind" class="text-xs text-muted-foreground">Type</Label>
						<select
							id="scen-kind"
							bind:value={scenKind}
							class="h-8 w-[110px] rounded-lg border border-input bg-transparent px-2 text-sm text-foreground outline-none focus-visible:border-ring"
						>
							<option value="call">Call</option>
							<option value="put">Put</option>
						</select>
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="scen-strike" class="text-xs text-muted-foreground">Strike</Label>
						<Input
							id="scen-strike"
							type="number"
							step="0.5"
							bind:value={scenStrike}
							placeholder={quote?.price != null ? fmtNum(quote.price, 2) : 'spot'}
							class="w-[110px]"
						/>
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="scen-side" class="text-xs text-muted-foreground">Side</Label>
						<select
							id="scen-side"
							bind:value={scenSide}
							class="h-8 w-[110px] rounded-lg border border-input bg-transparent px-2 text-sm text-foreground outline-none focus-visible:border-ring"
						>
							<option value="long">Long</option>
							<option value="short">Short</option>
						</select>
					</div>
					<div class="flex flex-col gap-1.5">
						<Label for="scen-dte" class="text-xs text-muted-foreground">DTE</Label>
						<Input id="scen-dte" type="number" bind:value={scenDte} min="1" max="365" class="w-[80px]" />
					</div>
					<Button onclick={runScenario} disabled={optScenarioLoading || quote?.price == null}>
						{optScenarioLoading ? 'Building…' : 'Diagram'}
					</Button>
				</div>

				{#if optScenarioError}
					<p class="mt-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
						{optScenarioError}
					</p>
				{/if}

				{#if optScenario}
					<div class="mt-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
						<StatCard
							label="Cost / contract"
							value={fmtMoney(optScenario.net_cost_per_contract)}
							sub="per share {fmtMoney(optScenario.net_cost_per_share)}"
						/>
						<StatCard
							label="Max profit"
							value={fmtMoney(optScenario.max_profit_per_contract)}
							sub="max loss {fmtMoney(optScenario.max_loss_per_contract)}"
							tone="gain"
						/>
						<StatCard
							label="Breakevens"
							value={optScenario.breakevens.length ? optScenario.breakevens.map((b) => fmtMoney(b, 2)).join(', ') : '—'}
							sub="at expiry"
						/>
						<StatCard
							label="Delta / Theta"
							value="{fmtNum(optScenario.greeks.delta, 3)} / {fmtNum(optScenario.greeks.theta, 4)}"
							sub="gamma {fmtNum(optScenario.greeks.gamma, 4)} · vega {fmtNum(optScenario.greeks.vega, 4)}"
						/>
					</div>
					<div class="mt-4">
						<Chart option={optScenarioOption} height="260px" />
					</div>
				{:else if optScenarioLoading}
					<p class="mt-3 text-xs text-muted-foreground">Building payoff diagram…</p>
				{:else}
					<p class="mt-3 text-xs text-muted-foreground">
						Pick a call/put, strike, side and days to expiry to see breakevens and the payoff at expiry vs today
						(model IV).
					</p>
				{/if}
			</SectionCard>

			<!-- Earnings & news -->
			<SectionCard title="Earnings &amp; News AI" description="AlphaSense-style summaries">
				{#snippet actions()}
					<div class="flex flex-wrap items-center gap-2">
						<Button size="sm" onclick={summarizeEarnings} disabled={summarizing}>
							{summarizing ? 'Summarizing…' : 'Summarize earnings'}
						</Button>
						<Button variant="secondary" size="sm" onclick={analyzeSentiment} disabled={sentimentLoading}>
							{sentimentLoading ? 'Analysing…' : 'News sentiment'}
						</Button>
						<Button variant="ghost" size="sm" onclick={loadNews} disabled={newsLoading} aria-label="Refresh news" title="Refresh news">
							↻
						</Button>
					</div>
				{/snippet}

				{#if earnSummary}
					<div class="mb-4 rounded-lg border bg-muted/30 p-3">
						<div class="mb-2 flex flex-wrap items-center gap-2">
							<span class="text-xs text-muted-foreground">Earnings summary</span>
							{#if earnSummary.earnings_date}
								<StatusBadge tone="muted">{earnSummary.earnings_date}</StatusBadge>
							{/if}
							{#if earnSummary.sentiment}
								<StatusBadge tone={sentimentTone(earnSummary.sentiment)}>{earnSummary.sentiment}</StatusBadge>
							{/if}
						</div>
						{#if earnSummary.summary}
							<p class="mb-2 max-w-[78ch] text-sm leading-relaxed">{earnSummary.summary}</p>
						{/if}
						{#if earnSummary.key_points?.length}
							<ul class="list-disc pl-5 text-xs leading-relaxed">
								{#each earnSummary.key_points as p (p)}
									<li>{p}</li>
								{/each}
							</ul>
						{/if}
						{#if earnSummary.note}
							<p class="mt-2 text-xs text-muted-foreground">{earnSummary.note}</p>
						{/if}
					</div>
				{/if}

				{#if newsSentiment}
					<div class="mb-4 rounded-lg border bg-muted/30 p-3">
						<div class="mb-2 flex flex-wrap items-center gap-2">
							<span class="text-xs text-muted-foreground">News sentiment</span>
							{#if newsSentiment.sentiment}
								<StatusBadge tone={sentimentTone(newsSentiment.sentiment)}>{newsSentiment.sentiment}</StatusBadge>
							{/if}
							{#if newsSentiment.score != null}
								<StatusBadge tone="muted">{newsSentiment.score}</StatusBadge>
							{/if}
						</div>
						{#if newsSentiment.headline}
							<p class="mb-2 text-xs text-muted-foreground">{newsSentiment.headline}</p>
						{/if}
						{#if newsSentiment.note}
							<p class="mb-2 text-xs text-muted-foreground">{newsSentiment.note}</p>
						{/if}
						{#if newsSentiment.top_articles?.length}
							<ul class="list-disc pl-5 text-xs leading-relaxed">
								{#each newsSentiment.top_articles.slice(0, 5) as a (a.url || a.title)}
									<li class="mb-1">
										{#if a.url}<a class="text-primary hover:underline" href={a.url} target="_blank" rel="noopener">{a.title}</a>{:else}{a.title}{/if}
									</li>
								{/each}
							</ul>
						{/if}
					</div>
				{/if}

				<h3 class="mb-2 text-sm font-semibold">Recent news</h3>
				{#if newsLoading}
					<p class="text-xs text-muted-foreground">Loading news…</p>
				{:else if newsError && !newsItems.length}
					<EmptyState title="News unavailable" description={newsError}>
						{#snippet action()}
							<Button variant="secondary" size="sm" onclick={loadNews}>↻ Retry</Button>
						{/snippet}
					</EmptyState>
				{:else if newsItems.length}
					<ul class="divide-y">
						{#each newsItems.slice(0, 10) as n (n.url || n.title)}
							<li class="py-2 text-sm leading-relaxed">
								{#if n.url}
									<a class="hover:text-primary hover:underline" href={n.url} target="_blank" rel="noopener">{n.title}</a>
								{:else}
									{n.title}
								{/if}
								<div class="mt-0.5 text-[11px] text-muted-foreground">
									{#if n.source}{n.source}{/if}{#if n.source && n.published_at} · {/if}{n.published_at}
								</div>
							</li>
						{/each}
					</ul>
				{:else}
					<p class="text-xs text-muted-foreground">No recent news</p>
				{/if}
			</SectionCard>

			<!-- Data quality -->
			{#if quality && quality.cached}
				<SectionCard title="Data quality">
					<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
						<StatCard label="Rows" value={fmtNum(quality.rows, 0)} />
						<StatCard
							label="Coverage"
							value="{fmtNum(quality.coverage_pct, 1)}%"
							tone={quality.coverage_pct >= 97 ? 'neutral' : 'warn'}
						/>
						<StatCard label="Zero-volume rows" value={fmtNum(quality.zero_volume_rows, 0)} />
						<StatCard
							label="Missing values"
							value={Object.keys(quality.nulls || {}).length ? JSON.stringify(quality.nulls) : 'none'}
						/>
					</div>
					{#if quality.longest_gaps?.length}
						<p class="mt-3 text-xs text-warn">
							<b>Gaps:</b> {quality.longest_gaps.map((g) => `${g.date} (${g.days}d)`).join(', ')}
						</p>
					{/if}
				</SectionCard>
			{/if}
		</div>
	</AsyncState>
</div>
