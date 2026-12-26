<script>
	/**
	 * Market Data — the cache browser. Same api.universe/symbols/data/profile/
	 * dataQuality/download/seed/runs calls and the same range logic; rewritten in
	 * runes (`$:` removed), with a shadcn Table for the cache, StatusBadge for the
	 * staleness/coverage chip, SectionCards for the panels and chart colours read
	 * from chart-theme.js at option-build time so the theme toggle follows.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtMoney, fmtNum } from '$lib/format';
	import Chart from '$lib/components/Chart.svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { cn } from '$lib/utils.js';
	import { axisDefaults, baseOption, chartTokens, tooltipDefaults } from '$lib/chart-theme.js';

	let universe = $state({});
	let cached = $state([]);
	let loading = $state(true);
	let error = $state('');
	let info = $state('');
	let downloading = $state(false);
	// Sorting is presentation only: it reorders the rows the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');

	let selectedSymbol = $state(null);
	let chartSeries = $state([]);
	let chartDates = $state([]);
	let candleData = $state([]);
	let useAdjusted = $state(true);

	// full cached daily history for the selected symbol
	let dailyDates = $state([]);
	let dailyCloses = $state([]);
	let dailyCandles = $state([]);

	const SORT_FIELDS = {
		symbol: 'symbol',
		name: 'symbol', // the name/group chips come from `universe`, so symbol is the stable key
		group: 'symbol',
		range: 'start',
		rows: 'rows'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const sortedCached = $derived(
		sortField ? sortRows(cached, byPath(sortField), { direction: sortDirection }) : cached
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	const RANGES = [
		{ key: '1d', label: '1D', days: 1 },
		{ key: '5d', label: '5D', days: 5 },
		{ key: '1m', label: '1M', days: 30 },
		{ key: '6m', label: '6M', days: 182 },
		{ key: 'ytd', label: 'YTD', ytd: true },
		{ key: '5y', label: '5Y', years: 5 },
		{ key: 'max', label: 'Max', max: true }
	];
	let range = $state('5y');
	let intradayLoading = $state(false);

	// The theme can change at runtime; bump a tick so every chart option is rebuilt
	// and re-reads the tokens instead of freezing the colours it saw at load.
	let themeTick = $state(0);

	function currentRange() {
		return RANGES.find((r) => r.key === range) || RANGES[5];
	}

	function sliceIndex(startDate) {
		if (!startDate) return 0;
		const t0 = new Date(`${startDate}T00:00:00`).getTime();
		for (let i = 0; i < dailyDates.length; i++) {
			if (new Date(`${dailyDates[i]}T00:00:00`).getTime() >= t0) return i;
		}
		return dailyDates.length;
	}

	function rangeStartDate() {
		const r = currentRange();
		if (r.max) return null;
		const base = dailyDates.length ? new Date(`${dailyDates[dailyDates.length - 1]}T00:00:00`) : new Date();
		const d = new Date(base.getTime());
		if (r.ytd) {
			d.setDate(1);
			d.setMonth(0);
		} else if (r.years) {
			d.setFullYear(d.getFullYear() - r.years);
		} else {
			d.setDate(d.getDate() - r.days);
		}
		return d.toISOString().slice(0, 10);
	}

	function applyDailyRange() {
		const start = rangeStartDate();
		const idx = sliceIndex(start);
		chartDates = dailyDates.slice(idx);
		chartSeries = dailyCloses.slice(idx);
		candleData = dailyCandles.slice(idx);
	}

	async function loadIntraday(symbol) {
		const r = currentRange();
		// Yahoo enforces minimum intervals; 1m works for 1d, 5m for up to ~7d.
		const interval = r.days <= 1 ? '1m' : '5m';
		const period = `${r.key === '1d' ? 1 : 5}d`;
		intradayLoading = true;
		try {
			const d = await api.intraday(symbol, { period, interval, limit: 800 });
			chartDates = d.data.map((x) => x.t);
			candleData = d.data.map((x) => [x.o, x.c, x.l, x.h]);
			chartSeries = d.data.map((x) => x.c);
			return;
		} catch {
			// Fall back to the daily window on failure (offline / no intraday).
			chartDates = dailyDates.slice(sliceIndex(rangeStartDate()));
			candleData = dailyCandles.slice(sliceIndex(rangeStartDate()));
			chartSeries = dailyCloses.slice(sliceIndex(rangeStartDate()));
		} finally {
			intradayLoading = false;
		}
	}

	async function applyRange(symbol) {
		if (!dailyDates.length) return;
		if (range === '1d' || range === '5d') {
			await loadIntraday(symbol);
		} else {
			applyDailyRange();
		}
	}

	async function load() {
		loading = true;
		error = '';
		try {
			const [u, s] = await Promise.all([api.universe(), api.symbols()]);
			universe = u;
			cached = s.symbols || [];
			if (!selectedSymbol && cached.length) selectSymbol(cached[0].symbol);
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	// Provider health is deliberately independent of `loading`: the cache table should
	// still render if the fetch log is empty or the endpoint fails.
	let providers = $state(null);
	let providersError = $state('');
	async function loadProviders() {
		try {
			providers = await api.dataProviders(24, 8);
			providersError = '';
		} catch (e) {
			providersError = e.message;
		}
	}

	// News archive: what was published by a date, and the Finnhub backfill that fills it.
	let archiveCount = $state(null);
	let backfill = $state(null);
	let backfillSymbols = $state('SPY, QQQ, RY.TO, SHOP.TO, ENB.TO');
	let backfillStart = $state(oneYearAgo());
	let backfillEnd = $state(today());
	let backfillError = $state('');

	function today() {
		return new Date().toISOString().slice(0, 10);
	}
	function oneYearAgo() {
		const d = new Date();
		d.setDate(d.getDate() - 300);
		return d.toISOString().slice(0, 10);
	}

	async function loadArchive() {
		try {
			const docs = await api.dataDocuments('', '', 1);
			archiveCount = docs.count ?? 0;
		} catch {
			archiveCount = null;
		}
		try {
			backfill = await api.archiveStatus();
		} catch {
			backfill = null;
		}
	}

	async function startBackfill() {
		backfillError = '';
		try {
			const symbols = backfillSymbols.split(',').map((s) => s.trim().toUpperCase()).filter(Boolean);
			backfill = await api.archiveBackfill({
				symbols,
				start: backfillStart,
				end: backfillEnd,
				chunk_days: 90
			});
			loadArchive();
		} catch (e) {
			backfillError = e.message;
		}
	}

	const PROVIDER_LABELS = { yahoo: 'Yahoo Finance', stooq: 'stooq' };

	/** Tone for a provider row: a rate limit is a warning, not an outage. */
	function providerTone(p) {
		if (p.calls === 0) return 'info';
		if (p.failed === 0) return 'gain';
		if (p.rate_limited > 0) return 'warn';
		return p.ok === 0 ? 'loss' : 'warn';
	}

	function providerLabel(p) {
		if (p.calls === 0) return 'idle';
		if (p.failed === 0) return 'healthy';
		if (p.rate_limited > 0) return 'rate limited';
		return p.ok === 0 ? 'failing' : 'degraded';
	}

	function timeAgo(ts) {
		if (!ts) return '—';
		const secs = Math.max(0, Math.round(Date.now() / 1000 - ts));
		if (secs < 60) return `${secs}s ago`;
		if (secs < 3600) return `${Math.round(secs / 60)}m ago`;
		if (secs < 86400) return `${Math.round(secs / 3600)}h ago`;
		return `${Math.round(secs / 86400)}d ago`;
	}

	onMount(() => {
		load();
		loadRuns();
		loadProviders();
		loadArchive();
		const mo = new MutationObserver(() => (themeTick = themeTick + 1));
		mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class', 'data-base'] });
		return () => mo.disconnect();
	});

	async function selectSymbol(sym) {
		selectedSymbol = sym;
		profile = null;
		quality = null;
		try {
			const d = await api.data(sym, { limit: 100000, adjusted: useAdjusted });
			const rows = d.data || [];
			dailyDates = rows.map((x) => x.t);
			chartSeries = rows.map((x) => x.c);
			dailyCloses = rows.map((x) => x.c);
			dailyCandles = rows.map((x) => [x.o, x.c, x.l, x.h]);
			await applyRange(sym);
			loadProfile(sym);
			loadQuality(sym);
		} catch (e) {
			error = e.message;
		}
	}

	// The Adjusted-prices switch is a bits-ui control, so the re-fetch is driven by
	// the state it binds rather than by a DOM event: whichever way the flip lands,
	// the chart follows, and the guard stops a double fetch if both fire.
	let adjustedLoad = null;

	$effect(() => {
		// Read the flag so this effect is tracked against it.
		useAdjusted;
		const sym = selectedSymbol;
		if (!sym) return;
		if (adjustedLoad === sym) return;
		adjustedLoad = sym;
		selectSymbol(sym).finally(() => {
			if (adjustedLoad === sym) adjustedLoad = null;
		});
	});

	async function loadProfile(sym) {
		try {
			profile = await api.profile(sym);
		} catch (e) {
			profile = { error: e.message };
		}
	}

	async function loadQuality(sym) {
		try {
			quality = await api.dataQuality(sym);
		} catch (e) {
			quality = { error: e.message };
		}
	}

	async function setRange(k) {
		range = k;
		if (selectedSymbol) {
			try {
				await applyRange(selectedSymbol);
			} catch (e) {
				error = e.message;
			}
		}
	}

	// Built from the tokens on every change of data or theme — never a hex here.
	const candleOption = $derived.by(() => {
		themeTick;
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: {
				trigger: 'axis',
				...tooltipDefaults(t),
				formatter: (ps) => {
					if (!ps?.length) return '';
					const p = ps[0];
					const k = p.data;
					if (!Array.isArray(k)) return `${p.axisValue}`;
					const [o, c, l, h] = k;
					return `${p.axisValue}<br/>O ${Number(o).toFixed(2)} &nbsp; C ${Number(c).toFixed(2)}<br/>L ${Number(l).toFixed(2)} &nbsp; H ${Number(h).toFixed(2)}`;
				}
			},
			xAxis: { type: 'category', data: chartDates, ...axisDefaults(t) },
			yAxis: { type: 'value', scale: true, ...axisDefaults(t) },
			dataZoom: [
				{ type: 'inside' },
				{
					type: 'slider',
					height: 18,
					bottom: 2,
					borderColor: t.grid,
					backgroundColor: t.tooltipBg,
					textStyle: { color: t.axis }
				}
			],
			series: [
				{
					name: selectedSymbol,
					type: 'candlestick',
					data: candleData,
					itemStyle: { color: t.gain, color0: t.loss, borderColor: t.gain, borderColor0: t.loss }
				}
			]
		};
	});

	async function downloadMany(symbols) {
		downloading = true;
		info = `Downloading ${symbols.length} symbols...`;
		try {
			const r = await api.download({ symbols, start: '1985-01-01', end: '2026-12-31', force: false });
			const ok = Object.values(r.results).filter((x) => x.ok).length;
			const fail = Object.keys(r.results).filter((k) => !r.results[k].ok);
			info = `Downloaded ${ok}/${symbols.length}. ${fail.length ? `Failed: ${fail.join(', ')}` : 'All successful.'}`;
			await load();
			loadProviders();
		} catch (e) {
			error = e.message;
		} finally {
			downloading = false;
		}
	}

	async function seedAll() {
		downloading = true;
		info = 'Seeding the core universe (60 symbols) from Yahoo Finance...';
		try {
			const r = await api.seed();
			const ok = Object.values(r.results).filter((x) => x.ok).length;
			info = `Seeded ${ok}/${Object.keys(r.results).length} symbols.`;
			await load();
			loadProviders();
		} catch (e) {
			error = e.message;
		} finally {
			downloading = false;
		}
	}

	let customSymbol = $state('');
	async function addCustom() {
		const sym = customSymbol.trim().toUpperCase();
		if (!sym) return;
		await downloadMany([sym]);
		customSymbol = '';
	}

	// saved runs
	let runs = $state([]);
	let runsLoaded = $state(false);
	let selRun = $state(null);

	let profile = $state(null);
	let quality = $state(null);

	// profile money formatting (presentation only)
	function fmtBig(v, dollars = true) {
		if (v === null || v === undefined || isNaN(v)) return '—';
		const abs = Math.abs(v);
		const sign = v < 0 ? '-' : '';
		const prefix = dollars ? '$' : '';
		const n = (x, digits) => x.toLocaleString('en-US', { maximumFractionDigits: digits });
		if (abs >= 1e12) return `${sign}${prefix}${n(abs / 1e12, 1)}T`;
		if (abs >= 1e9) return `${sign}${prefix}${n(abs / 1e9, 1)}B`;
		if (abs >= 1e6) return `${sign}${prefix}${n(abs / 1e6, 1)}M`;
		if (abs >= 1e3) return `${sign}${prefix}${n(abs / 1e3, 0)}K`;
		return `${sign}${prefix}${n(abs, 0)}`;
	}

	const PROFILE_LABELS = {
		market_cap: 'Market cap',
		enterprise_value: 'Enterprise value',
		revenue: 'Revenue',
		total_cash: 'Total cash',
		total_debt: 'Total debt',
		book_value: 'Book value',
		shares_outstanding: 'Shares outstanding',
		float_shares: 'Float shares',
		trailing_pe: 'P/E (trailing)',
		forward_pe: 'P/E (forward)',
		trailing_eps: 'EPS (trailing)',
		forward_eps: 'EPS (forward)',
		price_to_book: 'P/B',
		dividend_yield: 'Dividend yield',
		beta: 'Beta',
		debt_to_equity: 'Debt/Equity',
		return_on_equity: 'ROE',
		revenue_growth: 'Revenue growth',
		earnings_growth: 'Earnings growth',
		week_52_high: '52-week high',
		week_52_low: '52-week low'
	};
	const PROFILE_MONEY = ['market_cap', 'enterprise_value', 'revenue', 'total_cash', 'total_debt', 'book_value'];
	const PROFILE_SHARES = ['shares_outstanding', 'float_shares'];
	const PROFILE_EPS = ['trailing_eps', 'forward_eps'];
	const PROFILE_ORDER = [
		'market_cap', 'enterprise_value', 'revenue', 'total_cash', 'total_debt', 'book_value',
		'shares_outstanding', 'float_shares',
		'trailing_pe', 'forward_pe', 'price_to_book', 'beta',
		'trailing_eps', 'forward_eps',
		'dividend_yield', 'revenue_growth', 'earnings_growth', 'return_on_equity', 'debt_to_equity',
		'week_52_high', 'week_52_low'
	];

	function fmtProfile(k, v) {
		if (v == null) return '—';
		if (PROFILE_MONEY.includes(k)) return fmtBig(v, true);
		if (PROFILE_SHARES.includes(k)) return fmtBig(v, false);
		if (PROFILE_EPS.includes(k)) return fmtMoney(v, 2);
		if (k === 'week_52_high' || k === 'week_52_low') return fmtMoney(v, 2);
		if (typeof v === 'number') return fmtNum(v, 2);
		return v;
	}

	const profileCards = $derived(
		profile && !profile.error
			? [
					...PROFILE_ORDER.filter((k) => profile[k] != null && k !== 'week_52_high' && k !== 'week_52_low').map((k) => ({
						k,
						label: PROFILE_LABELS[k] || k.replace(/_/g, ' '),
						value: fmtProfile(k, profile[k])
					})),
					...(profile.week_52_low != null && profile.week_52_high != null
						? [{ k: '52w', label: '52-week range', value: `${fmtMoney(profile.week_52_low, 2)} – ${fmtMoney(profile.week_52_high, 2)}` }]
						: ['week_52_high', 'week_52_low'].filter((k) => profile[k] != null).map((k) => ({
								k,
								label: PROFILE_LABELS[k],
								value: fmtProfile(k, profile[k])
							}))),
					...Object.keys(profile)
						.filter((k) => !['symbol', 'error', ...PROFILE_ORDER].includes(k) && profile[k] != null)
						.map((k) => ({ k, label: k.replace(/_/g, ' '), value: fmtProfile(k, profile[k]) }))
				]
			: []
	);

	async function loadRuns() {
		try {
			const r = await api.runs.list();
			runs = (r.runs || []).slice().reverse();
			runsLoaded = true;
		} catch (e) {
			error = e.message;
		}
	}

	async function openRun(id) {
		try {
			selRun = await api.runs.get(id);
		} catch (e) {
			error = e.message;
		}
	}

	async function deleteRun(id) {
		try {
			await api.runs.del(id);
			selRun = null;
			await loadRuns();
		} catch (e) {
			error = e.message;
		}
	}

	/** Cache freshness / coverage → StatusBadge tone. */
	function cacheState(row) {
		const end = row?.end ? String(row.end).slice(0, 10) : '';
		if (!end) return { tone: 'muted', label: 'unknown' };
		const today = new Date().toISOString().slice(0, 10);
		const ageDays = Math.round((new Date(today).getTime() - new Date(end).getTime()) / 86400000);
		if (ageDays <= 5) return { tone: 'gain', label: 'fresh' };
		if (ageDays <= 21) return { tone: 'warn', label: `${ageDays}d stale` };
		return { tone: 'loss', label: `${ageDays}d stale` };
	}

	/** Trading-day coverage → StatusBadge tone. */
	function coverageTone(pct) {
		if (pct == null || Number.isNaN(Number(pct))) return 'muted';
		if (Number(pct) >= 97) return 'gain';
		if (Number(pct) >= 90) return 'warn';
		return 'loss';
	}

	function selRunMetricLabel(k) {
		return k.replace(/_/g, ' ');
	}

	function selRunMetricValue(k, v) {
		if (typeof v !== 'number') return v;
		const digits = 'sharpe,beta,sortino,calmar,payoff_ratio,expectancy'.includes(k)
			? 2
			: k.includes('return') || k.includes('drawdown') || k.includes('vol') || k.includes('var') || k.includes('cvar') || k.includes('rate') || k.includes('alpha')
				? 4
				: 0;
		return fmtNum(v, digits);
	}
</script>

<PageHeader
	title="Market Data"
	description="215 US and Canadian stocks, ETFs, indices, commodities and crypto. The 60 core symbols are seeded on first boot; the rest download the first time a backtest asks for them."
>
	{#snippet actions()}
		<div class="flex flex-wrap items-end gap-3">
			<div class="flex flex-col gap-1.5">
				<Label for="custom-symbol-input" class="text-xs text-muted-foreground">Add custom symbol</Label>
				<div class="flex items-center gap-2">
					<Input
						id="custom-symbol-input"
						class="w-[220px]"
						placeholder="e.g. RY.TO, BTC-USD, GC=F"
						bind:value={customSymbol}
						onkeydown={(e) => e.key === 'Enter' && addCustom()}
					/>
					<Button size="sm" onclick={addCustom} disabled={downloading || !customSymbol.trim()}>Add</Button>
				</div>
			</div>
			<Button variant="secondary" size="sm" onclick={seedAll} disabled={downloading}>Seed Full Universe</Button>
			<Button
				variant="secondary"
				size="sm"
				onclick={() => downloadMany(cached.map((r) => r.symbol))}
				disabled={downloading || !cached.length}>Refresh All</Button
			>
		</div>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">{error}</div>
	{/if}
	{#if info}
		<div class="rounded-lg border bg-muted/40 px-3 py-2 text-xs text-muted-foreground" aria-live="polite">{info}</div>
	{/if}

	<!-- Data sources: what happened when we went to the network -->
	<SectionCard title="Data sources" description="Yahoo Finance and stooq, last 24 hours of fetch attempts.">
		{#snippet actions()}
			<Button variant="outline" size="sm" onclick={loadProviders}>Refresh</Button>
		{/snippet}
		{#if providersError}
			<p class="text-xs text-muted-foreground">
				Provider health is unavailable: {providersError}
			</p>
		{:else if !providers}
			<div class="flex items-center gap-2 text-xs text-muted-foreground">
				<span class="inline-block h-3 w-3 animate-pulse rounded-full bg-muted"></span>
				Reading the fetch log…
			</div>
		{:else}
			<div class="grid gap-4 md:grid-cols-2">
				{#each providers.providers as p (p.provider)}
					<div class="rounded-lg border px-3 py-2">
						<div class="flex items-center justify-between gap-2">
							<span class="text-sm font-medium">{PROVIDER_LABELS[p.provider] ?? p.provider}</span>
							<StatusBadge tone={providerTone(p)}>{providerLabel(p)}</StatusBadge>
						</div>
						<dl class="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-muted-foreground">
							<dt>Calls</dt><dd class="text-right tabular-nums text-foreground">{fmtNum(p.calls, 0)}</dd>
							<dt>Failures</dt><dd class="text-right tabular-nums text-foreground">{fmtNum(p.failed, 0)}</dd>
							<dt>Rate limited</dt><dd class="text-right tabular-nums text-foreground">{fmtNum(p.rate_limited, 0)}</dd>
							<dt>Rows returned</dt><dd class="text-right tabular-nums text-foreground">{fmtNum(p.rows, 0)}</dd>
							<dt>p95 latency</dt><dd class="text-right tabular-nums text-foreground">{p.p95_ms == null ? '—' : `${fmtNum(p.p95_ms, 0)} ms`}</dd>
							<dt>Last success</dt><dd class="text-right text-foreground">{timeAgo(p.last_ok)}</dd>
						</dl>
						{#if p.last_error}
							<p class="mt-2 border-t pt-2 text-xs text-muted-foreground">
								<span class="text-foreground">{p.last_error.symbol || 'unknown'}</span>
								· {p.last_error.error_class || 'error'}
								{#if p.last_error.status}· HTTP {p.last_error.status}{/if}
								· {timeAgo(p.last_error.ts)}
							</p>
						{/if}
					</div>
				{:else}
					<p class="text-xs text-muted-foreground">
						No fetch attempts recorded in the last 24 hours. Download or refresh a symbol to start filling the log.
					</p>
				{/each}
			</div>

			{#if providers.recent_failures?.length}
				<div class="mt-4">
					<p class="mb-2 text-xs font-medium text-muted-foreground">Recent failures</p>
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>When</TableHead>
								<TableHead>Provider</TableHead>
								<TableHead>Symbol</TableHead>
								<TableHead>Error</TableHead>
								<TableHead class="text-right">Status</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each providers.recent_failures as f (f.seq)}
								<TableRow>
									<TableCell class="text-xs text-muted-foreground">{timeAgo(f.ts)}</TableCell>
									<TableCell class="text-xs">{f.provider}</TableCell>
									<TableCell class="font-medium">{f.symbol || '—'}</TableCell>
									<TableCell class="text-xs text-muted-foreground">
										{f.error_class || 'error'}{#if f.rate_limited}<span class="ml-1 text-warn">rate limited</span>{/if}
									</TableCell>
									<TableCell class="text-right text-xs tabular-nums">{f.status ?? '—'}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</div>
			{/if}
		{/if}
	</SectionCard>

	<SectionCard
		title="News archive"
		description="Point-in-time headlines, stored with their publication date. A dated run reads these instead of being told the news is unknown."
	>
		{#snippet actions()}
			<StatusBadge tone="info">{archiveCount ?? '?'} documents</StatusBadge>
		{/snippet}
		{#if backfillError}
			<p class="text-xs text-destructive">{backfillError}</p>
		{/if}
		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<div class="lg:col-span-2">
				<Label for="archive-symbols" class="text-xs text-muted-foreground">Symbols to backfill</Label>
				<Input id="archive-symbols" bind:value={backfillSymbols} placeholder="SPY, QQQ, RY.TO" />
			</div>
			<div>
				<Label for="archive-start" class="text-xs text-muted-foreground">From</Label>
				<Input id="archive-start" type="date" bind:value={backfillStart} />
			</div>
			<div>
				<Label for="archive-end" class="text-xs text-muted-foreground">To</Label>
				<Input id="archive-end" type="date" bind:value={backfillEnd} />
			</div>
		</div>
		<div class="mt-3 flex flex-wrap items-center gap-3">
			<Button size="sm" onclick={startBackfill} disabled={backfill?.running}>
				{backfill?.running ? 'Backfilling?' : 'Backfill from Finnhub'}
			</Button>
			{#if backfill}
				<span class="text-xs text-muted-foreground">
					{backfill.symbols_done ?? 0}/{backfill.symbols_total ?? 0} symbols ?
					{backfill.calls ?? 0} calls ? {backfill.saved ?? 0} saved
					{#if backfill.current}? {backfill.current}{/if}
					{#if backfill.errors?.length}? {backfill.errors.length} error(s){/if}
				</span>
			{/if}
			<span class="text-[11px] text-muted-foreground">Free tier serves one year; paced at ~1 call/second.</span>
		</div>
	</SectionCard>

	<div class="grid gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
		<!-- Cached instruments -->
		<SectionCard title="Cached instruments" flush overflow="visible">
			{#snippet actions()}
				<StatusBadge tone="info">{cached.length}</StatusBadge>
			{/snippet}
			<AsyncState
				{loading}
				error=""
				isEmpty={!cached.length}
				rows={6}
				emptyTitle="No cached instruments yet"
				emptyDescription="Download at least one symbol before backtesting — type a ticker above and hit Add, or seed the full universe."
			>
				{#snippet empty()}
					<EmptyState
						title="No cached instruments yet"
						description="Download at least one symbol before backtesting. Type a ticker (e.g. SPY, RY.TO, BTC-USD) above and hit Add, or seed the full universe."
					/>
				{/snippet}
				<Table sticky class="max-h-[520px]">
					<TableHeader>
						<TableRow>
							<SortHeader column="symbol" label="Symbol" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="name" label="Name" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="group" label="Group" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="range" label="Range" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="rows" label="Rows" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<TableHead>Cache</TableHead>
							<TableHead></TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each sortedCached as row (row.symbol)}
							<TableRow
								data-state={selectedSymbol === row.symbol ? 'selected' : undefined}
								class="cursor-pointer"
								onclick={() => selectSymbol(row.symbol)}
							>
								<TableCell><StatusBadge tone="info">{row.symbol}</StatusBadge></TableCell>
								<TableCell class="max-w-[180px] truncate text-xs">{universe[row.symbol]?.name || row.symbol}</TableCell>
								<TableCell class="text-xs">{universe[row.symbol]?.group || '—'}</TableCell>
								<TableCell class="tnum text-[11.5px]">
									{row.start && row.end ? `${row.start} → ${row.end}` : '—'}
								</TableCell>
								<TableCell class="tnum text-right">{row.rows != null ? fmtNum(row.rows, 0) : '—'}</TableCell>
								<TableCell>
									<StatusBadge tone={cacheState(row).tone}>{cacheState(row).label}</StatusBadge>
								</TableCell>
								<TableCell class="text-right">
									<Button
										variant="ghost"
										size="icon-xs"
										href={`/dive/${encodeURIComponent(row.symbol)}`}
										aria-label="Deep dive {row.symbol}"
										title="Deep dive"
										onclick={(e) => e.stopPropagation()}>↪</Button
									>
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</AsyncState>
		</SectionCard>

		<!-- Price history -->
		<SectionCard
			title={selectedSymbol
				? `${universe[selectedSymbol]?.name || selectedSymbol} (${selectedSymbol}) — ${currentRange().label} candles`
				: 'Price history'}
		>
			{#snippet actions()}
				{#if selectedSymbol}
					<div class="flex flex-wrap items-center gap-3">
						<div class="flex items-center gap-2">
							<Switch id="data-adjusted" bind:checked={useAdjusted} size="sm" />
							<Label for="data-adjusted" class="text-xs text-muted-foreground">Adjusted prices</Label>
						</div>
						<div class="flex items-center gap-1 rounded-lg border p-0.5" role="group" aria-label="Chart range">
							{#each RANGES as r (r.key)}
								<Button
									size="xs"
									variant={r.key === range ? 'secondary' : 'ghost'}
									aria-pressed={r.key === range}
									onclick={() => setRange(r.key)}>{r.label}</Button
								>
							{/each}
						</div>
					</div>
				{/if}
			{/snippet}

			{#if selectedSymbol}
				{#if intradayLoading}
					<p class="mb-2 text-xs text-muted-foreground" aria-live="polite">Loading intraday data…</p>
				{/if}
				<Chart option={candleOption} height="460px" />
			{:else}
				<EmptyState title="No symbol selected" description="Select a symbol to view price history." />
			{/if}
		</SectionCard>
	</div>

	<!-- Profile & data quality -->
	<SectionCard
		title={selectedSymbol ? `${selectedSymbol} — Profile & Data Quality` : 'Profile & Data Quality'}
	>
		{#if !selectedSymbol}
			<EmptyState title="No symbol selected" description="Select a symbol to see its profile and data quality." />
		{:else}
			<div class="grid gap-6 lg:grid-cols-2">
				<div class="space-y-4">
					<h3 class="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Profile</h3>
					<AsyncState
						loading={profile === null}
						error={profile?.error ? profile.error : ''}
						isEmpty={false}
						rows={4}
						retry={() => loadProfile(selectedSymbol)}
					>
						<dl class="grid gap-x-6 gap-y-2 sm:grid-cols-2">
							{#each profileCards as c (c.k)}
								<div class="flex items-baseline justify-between gap-3 border-b py-1.5 last:border-b-0">
									<dt class="text-xs text-muted-foreground">{c.label}</dt>
									<dd class="tnum text-right text-[13px] font-medium">{c.value}</dd>
								</div>
							{/each}
						</dl>
					</AsyncState>
				</div>

				<div class="space-y-4">
					<h3 class="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">Data quality</h3>
					<AsyncState
						loading={quality === null}
						error={quality?.error ? quality.error : ''}
						isEmpty={false}
						rows={4}
						retry={() => loadQuality(selectedSymbol)}
					>
						<div class="grid gap-3 sm:grid-cols-2">
							<StatCard label="Start" value={quality.start} />
							<StatCard label="End" value={quality.end} />
							<StatCard label="Rows" value={fmtNum(quality.rows, 0)} />
							<StatCard
								label="Trading-day coverage"
								value="{fmtNum(quality.coverage_pct, 1)}%"
								sub="{quality.calendar_span_days}d span"
								tone={coverageTone(quality.coverage_pct) === 'gain' ? 'neutral' : coverageTone(quality.coverage_pct) === 'loss' ? 'loss' : 'warn'}
							/>
							<StatCard label="Zero-volume rows" value={fmtNum(quality.zero_volume_rows, 0)} />
							<StatCard
								label="Missing values"
								value={Object.keys(quality.nulls || {}).length ? JSON.stringify(quality.nulls) : 'none'}
							/>
						</div>
						<div class="mt-3 flex flex-wrap gap-2">
							<StatusBadge tone={coverageTone(quality.coverage_pct)}>
								coverage {fmtNum(quality.coverage_pct, 1)}%
							</StatusBadge>
							{#if quality.zero_volume_rows}
								<StatusBadge tone="warn">{fmtNum(quality.zero_volume_rows, 0)} zero-volume rows</StatusBadge>
							{/if}
						</div>
						{#if quality.longest_gaps?.length}
							<p class="mt-3 text-xs text-muted-foreground">
								<span class="font-semibold text-foreground">Longest gaps:</span>
								{quality.longest_gaps.map((g) => `${g.date} (${g.days}d)`).join(', ')}
							</p>
						{/if}
						{#if quality.thin_months?.length}
							<p class="mt-2 text-xs text-warn">
								<span class="font-semibold">Thin months:</span> {quality.thin_months.join(', ')}
							</p>
						{/if}
					</AsyncState>
				</div>
			</div>
		{/if}
	</SectionCard>

	<!-- Saved runs -->
	<SectionCard title="Saved runs ({runs.length})">
		{#if runs.length}
			<div class="grid gap-4 lg:grid-cols-[300px_minmax(0,1fr)]">
				<div class="max-h-[360px] space-y-1 overflow-y-auto">
					{#each runs as r (r.id)}
						<button
							type="button"
							class={cn(
								'block w-full rounded-md px-2.5 py-2 text-left transition-colors hover:bg-accent',
								selRun?.id === r.id && 'bg-accent'
							)}
							aria-current={selRun?.id === r.id ? 'true' : undefined}
							onclick={() => openRun(r.id)}
						>
							<div class="text-[13px] font-semibold">{r.name || `${r.symbol} · ${r.strategy}`}</div>
							<div class="tnum text-[11px] text-muted-foreground">
								{r.symbol} · {r.strategy} · {r.start.slice(0, 10)} → {r.end.slice(0, 10)}
							</div>
						</button>
					{/each}
				</div>
				<div>
					{#if selRun}
						<div class="mb-3 flex flex-wrap items-center gap-3">
							<h3 class="text-sm font-semibold">{selRun.name || `${selRun.symbol} · ${selRun.strategy}`}</h3>
							<Button variant="secondary" size="sm" class="ml-auto" onclick={() => deleteRun(selRun.id)}>
								Delete
							</Button>
						</div>
						<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4 compact-stats">
							{#each Object.entries(selRun.metrics || {}) as [k, v] (k)}
								{#if !['symbols'].includes(k)}
									<StatCard label={selRunMetricLabel(k)} value={selRunMetricValue(k, v)} />
								{/if}
							{/each}
						</div>
					{:else}
						<EmptyState title="No run selected" description="Select a saved run to inspect its metrics." />
					{/if}
				</div>
			</div>
		{:else}
			<EmptyState
				title={runsLoaded ? 'No saved runs yet' : 'Loading saved runs…'}
				description={runsLoaded
					? 'Head to the Backtest Studio and click "Save run to library".'
					: 'Fetching the run library from the backend.'}
			/>
		{/if}
	</SectionCard>
</div>

<style>
	/* Saved-run metrics are a reference table of ~20 values, not headline
	   numbers: StatCard's default 2xl value would swamp the panel, so this grid
	   drops it to the table-ish size. Colours still come from the tokens. */
	.compact-stats :global(.tnum) {
		font-size: 13px;
	}
</style>
