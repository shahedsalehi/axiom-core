<script>
	/**
	 * Dashboard — the one page that has to be excellent.
	 *
	 * Structure: PageHeader (with the backend status strip as page chrome) →
	 * StatCard grid → Today's Briefing → connectivity → chart + live quotes.
	 * Loading/error/empty all go through AsyncState; every number is a StatCard
	 * or a .tnum table cell, and the chart reads its colours from chart-theme.js
	 * so a theme toggle re-reads the tokens.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import * as Popover from '$lib/components/ui/popover/index.js';
	import { Badge } from '$lib/components/ui/badge/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { fmtPct, fmtNum, fmtSigned } from '$lib/format';
	import { baseOption, tooltipDefaults, chartTokens } from '$lib/chart-theme.js';
	import { cn } from '$lib/utils.js';

	// --- core dashboard state ---
	let universe = $state({});
	let cached = $state([]);
	let health = $state({});
	let meta = $state({});
	let loading = $state(true);
	let error = $state('');
	let chartData = $state({ dates: [], spy: [], qqq: [], ndx: [] });

	// --- connectivity ---
	let conn = $state({});
	let connLog = $state([]);
	let showConnLog = $state(false);
	let connLogLoading = $state(false);
	let connLogLoaded = $state(false);
	let connError = $state('');
	let connLogError = $state('');
	const CONN_ENDPOINTS = ['query1', 'query2', 'quote', 'stooq'];

	// --- System status + digest (dashboard briefing) — local helpers only, do NOT use $lib/api ---
	let sysHealth = $state(null);
	let sysHealthError = $state('');
	let digest = $state(null);
	let digestLoading = $state(false);
	let digestError = $state('');
	let digestDays = $state(1);

	async function getJSON(path) {
		const r = await fetch(path);
		if (!r.ok) {
			let detail = `HTTP ${r.status}`;
			try {
				const body = await r.json();
				if (body?.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
			} catch {
				/* ignore */
			}
			throw new Error(detail);
		}
		return r.json();
	}

	function fmtUptime(secs) {
		if (secs == null || Number.isNaN(secs)) return '—';
		const s = Math.floor(secs);
		if (s < 60) return `up ${s}s`;
		const m = Math.floor(s / 60);
		if (m < 60) return `up ${m}m`;
		const h = Math.floor(m / 60);
		const remM = m % 60;
		if (h < 24) return remM ? `up ${h}h ${remM}m` : `up ${h}h`;
		const d = Math.floor(h / 24);
		const remH = h % 24;
		return remH ? `up ${d}d ${remH}h` : `up ${d}d`;
	}

	function fmtAgeHours(h) {
		if (h == null) return '—';
		const v = Number(h);
		if (Number.isNaN(v)) return String(h);
		if (v < 1) {
			const mins = Math.round(v * 60);
			return `${mins}m ago`;
		}
		if (v < 24) return `${v.toFixed(1)}h ago`;
		const d = v / 24;
		return `${d.toFixed(1)}d ago`;
	}

	async function loadSystemHealth() {
		try {
			const d = await getJSON('/api/system/health');
			sysHealth = d;
			sysHealthError = '';
		} catch (e) {
			sysHealthError = e.message || 'unreachable';
		}
	}

	async function loadDigest() {
		digestLoading = true;
		digestError = '';
		try {
			const d = await getJSON(`/api/digest?days=${digestDays}`);
			digest = d;
		} catch (e) {
			digestError = e.message || 'failed to load briefing';
		} finally {
			digestLoading = false;
		}
	}

	/** Digest payloads are grouped, so grouping happens in JS — no re-fetch. */
	const digestEvents = $derived(
		digest?.events_by_date
			? Object.entries(digest.events_by_date).sort((a, b) => b[0].localeCompare(a[0]))
			: []
	);

	const digestMovers = $derived(
		Array.isArray(digest?.movers)
			? [...digest.movers]
					.sort((a, b) => Math.abs(b.change_pct ?? 0) - Math.abs(a.change_pct ?? 0))
					.slice(0, 5)
			: []
	);

	// --- briefing tiles: presence of the two "today" lists --------------------
	// Events and movers are the only briefing tiles that are routinely empty, and
	// two half-empty panels side by side is a large area saying nothing. When both
	// are empty they collapse into one compact line; when either has data the
	// two-column layout is kept, because a populated list needs the width.
	const eventsEmpty = $derived(digestEvents.length === 0);
	const moversEmpty = $derived(digestMovers.length === 0);
	const briefingTodayEmpty = $derived(eventsEmpty && moversEmpty);

	/** The shared label style for all five briefing tile headings. */
	const TILE_TITLE = 'mb-2 text-[11px] font-bold uppercase tracking-wider text-muted-foreground';

	/** EmptyState at a reduced size — for a line that costs one row, not a panel. */
	const COMPACT_EMPTY_STATE = 'items-start px-3 py-2 text-left';

	function fmtDigestGenerated(at) {
		if (!at) return '';
		try {
			return new Date(at).toLocaleString();
		} catch {
			return String(at);
		}
	}

	function evalLabel(ev) {
		if (ev == null) return '—';
		if (typeof ev === 'string') return ev;
		if (typeof ev === 'object') return ev.status || ev.label || ev.verdict || JSON.stringify(ev);
		return String(ev);
	}

	async function loadConnectivity() {
		try {
			conn = await api.connectivity();
			connError = '';
		} catch (e) {
			connError = e.message;
		}
	}

	function relTime(ts) {
		if (!ts) return '—';
		const s = Math.floor(Date.now() / 1000 - ts);
		if (s < 5) return 'just now';
		if (s < 60) return `${s}s ago`;
		const m = Math.floor(s / 60);
		if (m < 60) return `${m}m ago`;
		const h = Math.floor(m / 60);
		if (h < 24) return `${h}h ago`;
		return `${Math.floor(h / 24)}d ago`;
	}

	/** Connectivity state → StatusBadge tone + label. */
	function connStateInfo(c) {
		switch (c.state) {
			case 'ok':
				return { label: 'OK', tone: 'gain' };
			case 'degraded':
				return { label: 'Degraded', tone: 'warn' };
			case 'down':
				return { label: 'Down', tone: 'loss' };
			default:
				return { label: 'Unknown', tone: 'muted' };
		}
	}

	function connEndpoints(c) {
		const eps = c.endpoints || {};
		return CONN_ENDPOINTS.map((name) => {
			const e = eps[name] || {};
			let tone = 'loss';
			let status = e.status ?? 'err';
			if (e.status === 200) tone = 'gain';
			else if (e.info && (e.status === 401 || e.status === 429)) tone = 'warn';
			else if (e.status == null) tone = 'muted';
			return {
				name,
				status,
				tone,
				latency: e.latency_ms,
				title: e.body || `${name} — ${e.status ?? 'no response'}`
			};
		});
	}

	/** Endpoint tone → the dot's background, in one place (dot + popover). */
	const endpointDotClass = {
		gain: 'bg-gain',
		warn: 'bg-warn',
		loss: 'bg-loss',
		muted: 'bg-muted-foreground'
	};

	/** Endpoint tone → the tone colour for text. */
	const endpointTextClass = {
		gain: 'text-gain',
		warn: 'text-warn',
		loss: 'text-loss',
		muted: 'text-muted-foreground'
	};

	/** "OK · 133 ms" — the compact one-line form of the connectivity state. */
	function connBrief(c) {
		const info = connStateInfo(c);
		const ms = c?.latency_ms;
		return ms != null ? `${info.label} · ${Math.round(ms)} ms` : info.label;
	}

	/** Event name → text tone. Only recovered/fetch_fail are semantic. */
	function connEventClass(ev) {
		if (ev.event === 'recovered') return 'text-gain';
		if (ev.event === 'fetch_fail') return 'text-loss';
		return 'text-muted-foreground';
	}

	async function toggleConnLog() {
		showConnLog = !showConnLog;
		if (!showConnLog || connLogLoaded || connLogLoading) return;
		connLogLoading = true;
		connLogError = '';
		try {
			const r = await api.connectivityLog(20);
			connLog = Array.isArray(r) ? r : r.events || [];
			connLogLoaded = true;
		} catch (e) {
			connLog = [];
			connLogError = e.message;
		} finally {
			connLogLoading = false;
		}
	}

	async function load() {
		loading = true;
		error = '';
		try {
			const [u, s, h, m] = await Promise.all([api.universe(), api.symbols(), api.health(), api.meta()]);
			universe = u;
			cached = s.symbols || [];
			health = h;
			meta = m;
			const spy = await api.data('SPY', { start: '2018-01-01', limit: 2500 });
			const qqq = await api.data('QQQ', { start: '2018-01-01', limit: 2500 });
			const ndx = await api.data('^NDX', { start: '2018-01-01', limit: 2500 });
			const dates = spy.data.map((d) => d.t);
			const norm = (series) => {
				const first = series.data[0]?.c || 1;
				return series.data.map((d) => d.c / first);
			};
			chartData = { dates, spy: norm(spy), qqq: norm(qqq), ndx: norm(ndx) };
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	// The theme can change at runtime; bump a tick so the chart option is rebuilt
	// and re-reads the tokens instead of freezing the colours it saw at load.
	let themeTick = $state(0);

	onMount(() => {
		load();
		loadConnectivity();
		refreshQuotes();
		loadSystemHealth();
		loadDigest();
		const t = setInterval(refreshQuotes, 30000);
		const sysT = setInterval(loadSystemHealth, 60000);
		// Both markers matter: the shell toggles the `dark` class for shadcn and
		// keeps `data-theme` for the legacy sheet.
		const mo = new MutationObserver(() => (themeTick += 1));
		mo.observe(document.documentElement, {
			attributes: true,
			attributeFilter: ['data-theme', 'class', 'data-base']
		});
		return () => {
			clearInterval(t);
			clearInterval(sysT);
			mo.disconnect();
		};
	});

	// onboarding tour (#36): 3-step "start here", shown on first visit
	const TOUR_KEY = 'axiom-tour-done';
	const tourSteps = [
		{
			title: 'Welcome to the Axiom Research Desk',
			body: 'Three screens get you from zero to a researched strategy: add data, backtest it, and let the research agent stress-test it.',
			link: null,
			cta: 'Next'
		},
		{
			title: '1 · Add market data',
			body: 'Go to Market Data to download symbols (or type any Yahoo ticker — it auto-fetches on first use). Check the profile and data-quality panels for gaps.',
			link: '/data',
			cta: 'Open Data →'
		},
		{
			title: '2 · Backtest & stress-test',
			body: 'Backtest Studio runs any strategy with costs and risk controls. Analytics adds walk-forward, sweeps, curve-fit diagnostics, scenarios, Monte Carlo and a retirement solver.',
			link: '/backtest',
			cta: 'Open Backtest →'
		},
		{
			title: '3 · Ask the research agent',
			body: 'Research turns a one-line brief into real experiments on the engine (with a critic pass that flags risks). Save learnings to the knowledge base and schedule re-runs.',
			link: '/research',
			cta: 'Open Research →'
		}
	];
	let tourStep = $state(0);
	let showTour = $state(false);

	onMount(() => {
		try {
			if (!localStorage.getItem(TOUR_KEY)) {
				showTour = true;
				tourStep = 0;
			}
		} catch {
			/* ignore */
		}
	});

	function tourNext() {
		if (tourStep < tourSteps.length - 1) tourStep++;
		else tourClose();
	}

	function tourClose() {
		showTour = false;
		try {
			localStorage.setItem(TOUR_KEY, '1');
		} catch {
			/* ignore */
		}
	}

	// Built from the tokens on every change of data or theme — never a hex here.
	const option = $derived.by(() => {
		themeTick;
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			legend: {
				top: 0,
				left: 0,
				icon: 'roundRect',
				itemWidth: 14,
				itemHeight: 8,
				textStyle: { color: t.axis, fontSize: 11 }
			},
			grid: { left: 48, right: 16, top: 40, bottom: 28 },
			xAxis: { type: 'category', data: chartData.dates, axisLine: { show: false }, axisLabel: { color: t.axis, fontSize: 11 } },
			yAxis: {
				type: 'value',
				scale: true,
				splitLine: { lineStyle: { color: t.grid, type: 'dashed' } },
				axisLine: { show: false },
				axisLabel: { color: t.axis, fontSize: 11, formatter: (v) => Number(v).toFixed(2) }
			},
			series: [
				{
					name: 'SPY',
					type: 'line',
					data: chartData.spy,
					showSymbol: false,
					lineStyle: { width: 2.2 },
					itemStyle: { color: t.series[0] },
					areaStyle: { opacity: 0.08, color: t.series[0] }
				},
				{
					name: 'QQQ',
					type: 'line',
					data: chartData.qqq,
					showSymbol: false,
					lineStyle: { width: 2 },
					itemStyle: { color: t.series[1] }
				},
				{
					name: 'NDX',
					type: 'line',
					data: chartData.ndx,
					showSymbol: false,
					lineStyle: { width: 1.8 },
					itemStyle: { color: t.series[4] }
				}
			]
		};
	});

	const DEFAULT_WATCHLIST = ['SPY', 'QQQ', '^NDX', 'RY.TO', 'SHOP.TO', 'AAPL', 'NVDA', 'BTC-USD'];
	const WATCH_KEY = 'axiom-watchlist';

	function loadWatchlist() {
		try {
			const saved = JSON.parse(localStorage.getItem(WATCH_KEY) || '[]');
			return Array.isArray(saved) && saved.length ? saved : DEFAULT_WATCHLIST;
		} catch {
			return DEFAULT_WATCHLIST;
		}
	}

	let watchSymbols = $state(loadWatchlist());
	let quotes = $state([]);
	let watchAdd = $state('');
	let watchlistLoading = $state(false);
	let watchError = $state('');

	function saveWatchlist() {
		localStorage.setItem(WATCH_KEY, JSON.stringify(watchSymbols));
	}

	function addWatchSymbol() {
		const sym = watchAdd.trim().toUpperCase();
		if (!sym || watchSymbols.includes(sym)) {
			watchAdd = '';
			return;
		}
		watchSymbols = [...watchSymbols, sym];
		watchAdd = '';
		saveWatchlist();
		refreshQuotes();
	}

	function removeWatchSymbol(sym) {
		watchSymbols = watchSymbols.filter((s) => s !== sym);
		saveWatchlist();
		refreshQuotes();
	}

	async function refreshQuotes() {
		watchlistLoading = true;
		try {
			const r = await api.quotes(watchSymbols);
			quotes = r.quotes
				.map((q) => ({
					symbol: q.symbol,
					price: q.price ?? null,
					chg: q.change_pct ?? null,
					prev: q.previous_close,
					error: q.error || null
				}))
				.filter((q) => !q.error);
			const failed = r.quotes.filter((q) => q.error).map((q) => q.symbol);
			const missing = watchSymbols.filter((s) => r.quotes.every((q) => q.symbol !== s));
			if (failed.length || missing.length) {
				watchError = `Unavailable: ${[...failed, ...missing].join(', ')}`;
			} else {
				watchError = '';
			}
		} catch (e) {
			watchError = e.message;
		} finally {
			watchlistLoading = false;
		}
	}

	// --- derived view state -------------------------------------------------
	const apiOnline = $derived(health.status === 'ok');
	const apiTone = $derived(apiOnline ? 'gain' : 'loss');
	const apiValue = $derived(apiOnline ? 'Online' : 'Offline');
	const staleSymbols = $derived(
		Array.isArray(sysHealth?.data?.stale_symbols) ? sysHealth.data.stale_symbols : []
	);

	// --- alerts (digest) presentation ---------------------------------------
	// The digest mixes two alert shapes: a *fired event*
	// ({ts, symbol, condition, value, price, detail}) and an *active alert*
	// ({id, symbol, condition, value, label, enabled, created_at, ...}). Neither
	// carries message/title/name, which is why the old renderer fell through to
	// JSON.stringify and printed the whole record. These helpers describe only
	// the fields that are actually there.

	/** Alert `condition` (price_above, pct_below, ...) -> readable words; '' if absent. */
	function alertCondition(c) {
		return typeof c === 'string' && c ? c.replace(/_/g, ' ') : '';
	}

	/** "price above 1.00" - condition and threshold, omitting whichever is missing. */
	function alertThreshold(a) {
		if (!a) return '';
		const condition = alertCondition(a.condition);
		const value = a.value == null || Number.isNaN(Number(a.value)) ? '' : fmtNum(Number(a.value), 2);
		return [condition, value].filter(Boolean).join(' ');
	}

	/** The fields the alerts panel knows how to render. */
	const ALERT_FIELDS = ['symbol', 'detail', 'label', 'condition', 'value', 'price', 'ts', 'created_at'];

	function alertIsKnown(a) {
		return !!a && typeof a === 'object' && ALERT_FIELDS.some((k) => a[k] != null);
	}

	/**
	 * Last resort for an alert shape we do not recognise: its own scalar fields as
	 * `key value` pairs. Never prints `undefined`, and never raw JSON.
	 */
	function alertFallback(a) {
		if (!a || typeof a !== 'object') return '';
		return Object.entries(a)
			.filter(([, v]) => v != null && ['string', 'number', 'boolean'].includes(typeof v))
			.map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`)
			.join(' · ');
	}

	/** Epoch seconds -> the absolute local time, for a `title` tooltip. */
	function absTime(ts) {
		if (!ts) return '';
		try {
			return new Date(ts * 1000).toLocaleString();
		} catch {
			return String(ts);
		}
	}

</script>

<PageHeader
	title="Market Overview"
	description="Live view of the locally-cached universe of US indices, ETFs, and Canadian equities."
>
	{#snippet actions()}
		<div class="flex flex-wrap items-center gap-2" aria-live="polite">
			{#if sysHealthError}
				<StatusBadge tone="loss" class="cursor-help" title={sysHealthError}>backend unreachable</StatusBadge>
			{/if}
			{#if sysHealth}
				<StatusBadge tone="muted" title="backend uptime">
					{fmtUptime(sysHealth.uptime_seconds)}
				</StatusBadge>
				{#if sysHealth.data}
					{#if staleSymbols.length}
						<!-- The trigger stays the same compact, truncating warn badge so the header
						     cannot overflow; the full list is now one click (or Enter/Space) away in a
						     popover instead of only in a title tooltip. -->
						<Popover.Root>
							<Popover.Trigger
								type="button"
								class="cursor-pointer rounded-full focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
								aria-label="{staleSymbols.length} stale symbols — show the full list"
							>
								<StatusBadge tone="warn" class="max-w-[40ch]">
									<span class="truncate"
										>{staleSymbols.slice(0, 4).join(', ')}{staleSymbols.length > 4
											? ` +${staleSymbols.length - 4} more`
										: ''}</span
									>
									<span class="shrink-0">stale</span>
								</StatusBadge>
							</Popover.Trigger>
							<Popover.Content align="end" class="w-80 max-w-[90vw]">
								<div class="text-[11px] font-semibold tracking-wider text-muted-foreground uppercase">
									{staleSymbols.length} stale {staleSymbols.length === 1 ? 'symbol' : 'symbols'}
								</div>
								<div class="max-h-64 overflow-y-auto">
									<div class="flex flex-wrap gap-1">
										{#each staleSymbols as s (s)}
											<Badge variant="secondary" class="font-mono text-[10px]">{s}</Badge>
										{/each}
									</div>
								</div>
							</Popover.Content>
						</Popover.Root>
					{:else}
						<StatusBadge tone="gain" title="{sysHealth.data.symbols_cached ?? '—'} symbols cached">
							data fresh · {sysHealth.data.symbols_cached ?? '—'} cached
						</StatusBadge>
					{/if}
				{/if}
				{#if sysHealth.connectivity}
					<StatusBadge
						tone={connStateInfo(sysHealth.connectivity).tone}
						class="cursor-help"
						title="connectivity latency {sysHealth.connectivity.latency_ms ?? '—'} ms"
					>
						{sysHealth.connectivity.state ?? 'unknown'}{sysHealth.connectivity.latency_ms != null
							? ` · ${Math.round(sysHealth.connectivity.latency_ms)} ms`
							: ''}
					</StatusBadge>
				{/if}
				{#if sysHealth.paper}
					{#if sysHealth.paper.configured}
						<StatusBadge tone="gain" title="paper broker configured">
							paper ok · {fmtAgeHours(sysHealth.paper.last_update_age_hours)}
						</StatusBadge>
					{:else}
						<StatusBadge tone="muted" title="paper broker not configured">paper not configured</StatusBadge>
					{/if}
				{/if}
			{:else if !sysHealthError}
				<span class="text-xs text-muted-foreground">Loading system status…</span>
			{/if}
		</div>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<!-- Today's Briefing -->
	<SectionCard
		title="Today's Briefing"
		description={digest?.generated_at ? `Generated ${fmtDigestGenerated(digest.generated_at)}` : ''}
	>
		{#snippet actions()}
			<div class="flex items-center gap-1 rounded-lg border p-0.5" role="group" aria-label="Briefing window">
				<Button
					size="xs"
					variant={digestDays === 1 ? 'secondary' : 'ghost'}
					aria-pressed={digestDays === 1}
					onclick={() => {
						digestDays = 1;
						loadDigest();
					}}>1d</Button
				>
				<Button
					size="xs"
					variant={digestDays === 7 ? 'secondary' : 'ghost'}
					aria-pressed={digestDays === 7}
					onclick={() => {
						digestDays = 7;
						loadDigest();
					}}>7d</Button
				>
			</div>
		{/snippet}

		<AsyncState
			loading={digestLoading && !digest}
			error={digestError && !digest ? digestError : ''}
			emptyWhen={!digest}
			rows={2}
			retry={loadDigest}
			emptyTitle="No briefing available"
			emptyDescription="The digest endpoint returned nothing for this window."
		>
			{#if digestError}
				<p class="mb-3 text-xs text-warn">{digestError} — showing cached briefing</p>
			{/if}
			<div class="grid gap-4 md:grid-cols-2">
				{#if briefingTodayEmpty}
					<!-- Both lists empty: one compact line instead of two half-empty
					     panels, spanning the row so a full-height column is not spent
					     on nothing. A loaded-but-empty payload is stated as such; a
					     loading payload is not mistaken for an empty one. -->
					<div class="min-w-0 rounded-lg border bg-muted/40 md:col-span-2">
						<EmptyState
							class={COMPACT_EMPTY_STATE}
							title="No events or movers today"
							description={digestLoading
								? 'Checking today’s calendar and watchlist…'
								: 'Quiet calendar, and no watchlist symbol has moved. Both lists appear here when they have something to say.'}
						>
							{#snippet icon()}
								<StatusBadge tone="muted" class="text-[10px]">events 0 · movers 0</StatusBadge>
							{/snippet}
						</EmptyState>
					</div>
				{:else}
					<!-- Events -->
					<div class="min-w-0 rounded-lg border bg-muted/40 p-3">
						<h3 class={TILE_TITLE}>Events</h3>
						{#if digestEvents.length}
							{#each digestEvents as [date, events] (date)}
								<div class="mt-2 mb-1 font-mono text-[11px] font-bold first:mt-0">{date}</div>
								{#each events as ev, i (ev.symbol + ev.type + ev.name + i)}
									<div class="flex flex-wrap items-center gap-1.5 border-b py-1 text-xs last:border-b-0">
										<StatusBadge tone="muted" class="text-[10px]">{ev.type || 'event'}</StatusBadge>
										{#if ev.symbol}
											<StatusBadge tone="info" class="text-[10px]">{ev.symbol}</StatusBadge>
										{/if}
										<span>{ev.name || ev.date || ''}</span>
									</div>
								{/each}
							{/each}
						{:else}
							<p class="text-xs text-muted-foreground">No events</p>
						{/if}
					</div>

					<!-- Watchlist movers -->
					<div class="min-w-0 rounded-lg border bg-muted/40 p-3">
						<h3 class={TILE_TITLE}>Watchlist movers</h3>
						{#if digestMovers.length}
							{#each digestMovers as m (m.symbol)}
								<div class="flex items-center justify-between gap-2 border-b py-1 last:border-b-0">
									<span class="font-mono text-xs font-semibold">{m.symbol}</span>
									<span class="tnum font-mono text-xs">
										{m.price != null ? fmtNum(m.price, 2) : '—'}
										<span class={cn('ml-1.5', (m.change_pct ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
											<!-- digest.movers change_pct is already a percent (digest.py multiplies by 100). -->
											{m.change_pct != null ? `${fmtSigned(m.change_pct)}%` : '—'}
										</span>
									</span>
								</div>
							{/each}
						{:else}
							<p class="text-xs text-muted-foreground">No movers</p>
						{/if}
					</div>
				{/if}

				<!-- Latest runs -->
				<div class="min-w-0 rounded-lg border bg-muted/40 p-3">
					<h3 class={TILE_TITLE}>Latest runs</h3>
					{#if Array.isArray(digest.latest_runs) && digest.latest_runs.length}
						{#each digest.latest_runs as r (r.id || r.name)}
							<div class="flex flex-col gap-0.5 border-b py-1 last:border-b-0">
								<span class="text-xs font-semibold">{r.name || r.id || '—'}</span>
								<span class="tnum text-[11px] text-muted-foreground">
									{r.symbol || '—'} · {r.strategy || '—'}
									{#if r.sharpe != null}
										· Sharpe {Number(r.sharpe).toFixed(2)}
									{/if}
									{#if r.total_return != null}
										· {fmtPct(r.total_return)}
									{/if}
									{#if r.age_hours != null}
										· {fmtAgeHours(r.age_hours)}
									{/if}
								</span>
							</div>
						{/each}
					{:else}
						<p class="text-xs text-muted-foreground">No recent runs</p>
					{/if}
				</div>

				<!-- Alerts -->
				<div class="min-w-0 rounded-lg border bg-muted/40 p-3">
					<h3 class={TILE_TITLE}>Alerts</h3>
					{#if Array.isArray(digest.alerts) && digest.alerts.length}
						{#each digest.alerts as a, i (a.id || i)}
							<div class="flex flex-col gap-0.5 border-b py-1 last:border-b-0">
								{#if alertIsKnown(a)}
									{@const threshold = alertThreshold(a)}
									{#if a.symbol || a.detail || a.label}
										<div class="flex flex-wrap items-center gap-1.5">
											{#if a.symbol}
												<StatusBadge tone="info" class="font-mono text-[10px]">{a.symbol}</StatusBadge>
											{/if}
											{#if a.detail}
												<span class="text-xs">{a.detail}</span>
											{:else if a.label}
												<span class="text-xs">{a.label}</span>
											{/if}
										</div>
									{/if}
									<div class="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
										{#if threshold}
											<StatusBadge tone="muted" class="text-[10px]">{threshold}</StatusBadge>
										{/if}
										{#if a.price != null}
											<span class="tnum font-mono">price {fmtNum(a.price, 2)}</span>
										{/if}
										{#if a.ts}
											<span title={absTime(a.ts)}>{relTime(a.ts)}</span>
										{:else if a.created_at}
											<span title={absTime(a.created_at)}>since {relTime(a.created_at)}</span>
										{/if}
										{#if a.enabled === false}
											<StatusBadge tone="warn" class="text-[10px]">paused</StatusBadge>
										{/if}
									</div>
								{:else}
									<span class="text-xs text-muted-foreground">{alertFallback(a)}</span>
								{/if}
							</div>
						{/each}
					{:else}
						<p class="text-xs text-muted-foreground">No alerts</p>
					{/if}
				</div>

				<!-- Recent plans -->
				<div class="min-w-0 rounded-lg border bg-muted/40 p-3">
					<h3 class="mb-2 text-[11px] font-bold uppercase tracking-wider text-muted-foreground">
						Recent plans
					</h3>
					{#if Array.isArray(digest.recent_plans) && digest.recent_plans.length}
						{#each digest.recent_plans as p (p.id)}
							<div class="flex items-center justify-between gap-2 border-b py-1 last:border-b-0">
								<span class="max-w-[220px] truncate text-xs" title={p.title || p.id}>{p.title || p.id}</span>
								<StatusBadge tone="muted" class="shrink-0 text-[10px]">{evalLabel(p.latest_evaluation)}</StatusBadge>
							</div>
						{/each}
					{:else}
						<p class="text-xs text-muted-foreground">No recent plans</p>
					{/if}
				</div>
			</div>
		</AsyncState>
	</SectionCard>

	<!-- Backend / data counters -->
	<AsyncState {loading} {error} emptyWhen={false} retry={load}>
		<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
			<StatCard label="Cached Instruments" value={cached.length} sub="{meta.universe_size || '—'} in master universe" />
			<StatCard label="Data Source" value={meta.data_source || 'Yahoo Finance'} sub="Local parquet cache" />
			{#if !apiOnline}
				<StatCard label="API Status" value={apiValue} tone={apiTone} sub="Server not responding" />
			{:else if health.yahoo && health.yahoo.reachable === false}
				<StatCard
					label="API Status"
					value={apiValue}
					tone="warn"
					sub="Market data source degraded — quotes may be stale, data is served from the local cache"
				/>
			{:else}
				<StatCard label="API Status" value={apiValue} sub="All systems operational" />
			{/if}
			<StatCard label="Strategies" value={meta.strategies || 9} sub="SMA/EMA/RSI/MACD/Donchian/..." />
		</div>
	</AsyncState>

	<!-- Market Data Connectivity -->
	<SectionCard title="Market Data Connectivity">
		{#snippet actions()}
			<div class="flex flex-wrap items-center gap-2">
				<!-- The state is the affordance; the per-source timings live in the
				     popover, so a raw `101 133 ms stooq err 12136 ms` dump never
				     occupies permanent space. The trigger is a real button (also the
				     popover's anchor), so it is keyboard-reachable on its own. -->
				<Popover.Root>
					<Popover.Trigger
						type="button"
						class="cursor-pointer rounded-full focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
						aria-label="Market data connectivity: {connStateInfo(conn).label}{conn.latency_ms != null
							? `, ${Math.round(conn.latency_ms)} ms`
							: ''}{connError ? ' — connectivity endpoint unreachable' : ''}. Show per-source detail"
					>
						<StatusBadge tone={connStateInfo(conn).tone}>{connBrief(conn)}</StatusBadge>
					</Popover.Trigger>
					<Popover.Content align="end" class="w-80 max-w-[90vw]">
						<Popover.Title class="text-[11px] font-semibold tracking-wider text-muted-foreground uppercase">
							Market data sources
						</Popover.Title>
						<div class="space-y-2.5">
							<div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
								<span>Last checked</span>
								<span class="tnum text-foreground" title={absTime(conn.last_check)}>{relTime(conn.last_check)}</span>
								{#if conn.recovered}
									<StatusBadge tone="gain" class="text-[10px]">recovered</StatusBadge>
								{/if}
							</div>
							{#each connEndpoints(conn) as ep (ep.name)}
								<div class="flex items-center gap-2">
									<span
										class={cn(
											'size-2 shrink-0 rounded-full',
											endpointDotClass[ep.tone] ?? endpointDotClass.muted
										)}
									></span>
									<span class="min-w-0 flex-1 truncate font-mono text-xs font-semibold">{ep.name}</span>
									<span class={cn('tnum font-mono text-xs', endpointTextClass[ep.tone] ?? endpointTextClass.muted)}>
										{ep.status}
									</span>
									<span class="tnum w-16 text-right font-mono text-[11px] text-muted-foreground">
										{ep.latency != null ? `${Math.round(ep.latency)} ms` : '—'}
									</span>
								</div>
							{/each}
						</div>
						<!-- The error text lives in the card body, where the unreachable
						     endpoint is explained once; the popover does not repeat it. -->
					</Popover.Content>
				</Popover.Root>
				<Button variant="secondary" size="sm" onclick={toggleConnLog}>
					{showConnLog ? 'Hide log' : 'Log'}
				</Button>
			</div>
		{/snippet}

		{#if connError}
			<p class="text-xs text-warn" title={connError}>
				Connectivity endpoint unreachable — source detail is unavailable.
			</p>
		{/if}

		{#if showConnLog}
			<div class="mt-3 max-h-56 overflow-y-auto rounded-lg border bg-muted/40 text-[11.5px]">
				{#if connLogLoading}
					<p class="p-3.5 text-center text-muted-foreground">Loading log…</p>
				{:else if connLogError}
					<p class="p-3.5 text-center text-loss">{connLogError}</p>
				{:else if !connLog.length}
					<p class="p-3.5 text-center text-muted-foreground">No events yet.</p>
				{:else}
					{#each connLog as ev (ev.ts + ev.event)}
						<div class="flex items-baseline gap-2.5 border-b px-2.5 py-1.5 last:border-b-0">
							<span class="tnum shrink-0 whitespace-nowrap font-mono text-muted-foreground">{relTime(ev.ts)}</span>
							<span class={cn('min-w-[72px] shrink-0 font-mono', connEventClass(ev))}>{ev.event}</span>
							<span class="w-[72px] shrink-0 text-muted-foreground">{ev.state || ''}</span>
							<span class="truncate text-muted-foreground" title={ev.detail || ''}>{ev.detail || ''}</span>
						</div>
					{/each}
				{/if}
			</div>
		{/if}
	</SectionCard>

	<!-- Chart + live quotes -->
	<div class="grid items-stretch gap-4 lg:grid-cols-[2fr_1fr]">
		<SectionCard title="Long-term performance (normalized)" class="flex flex-col">
			<div class="relative min-h-[340px] flex-1">
				<Chart {option} height="340px" {loading} />
			</div>
		</SectionCard>

		<SectionCard title="Live quotes" description="Refreshes every 30s">
			<div class="mb-2.5 flex gap-2">
				<Input
					bind:value={watchAdd}
					placeholder="Add symbol e.g. TSLA, RY.TO"
					aria-label="Add symbol to live quotes"
					class="flex-1"
					onkeydown={(e) => e.key === 'Enter' && addWatchSymbol()}
				/>
				<Button variant="secondary" size="sm" class="whitespace-nowrap" onclick={addWatchSymbol} disabled={!watchAdd.trim()}>
					Add
				</Button>
			</div>
			{#if watchError}
				<p class="mb-2 text-[11px] text-warn">{watchError}</p>
			{/if}
			{#if watchlistLoading}
				<p class="mb-2 flex items-center gap-2 text-xs text-muted-foreground">
					<span class="size-2 animate-pulse rounded-full bg-primary"></span> Updating quotes...
				</p>
			{/if}

			<AsyncState
				loading={false}
				emptyWhen={!quotes.length}
				emptyTitle="No quotes yet"
				emptyDescription="Add a symbol above to track it here."
			>
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Symbol</TableHead>
							<TableHead class="text-right">Last</TableHead>
							<TableHead class="text-right">Chg %</TableHead>
							<TableHead class="w-10"></TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each quotes as w (w.symbol)}
							<TableRow>
								<TableCell class="font-mono font-semibold">{w.symbol}</TableCell>
								<TableCell class="tnum text-right">{w.price == null ? '—' : fmtNum(w.price, 2)}</TableCell>
								<TableCell class={cn('tnum text-right', (w.chg ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
									{w.chg == null ? '—' : fmtPct(w.chg)}
								</TableCell>
								<TableCell class="text-right">
									<Button
										variant="ghost"
										size="icon-xs"
										onclick={() => removeWatchSymbol(w.symbol)}
										aria-label="Remove {w.symbol} from live quotes"
										title="Remove {w.symbol}"
									>
										✕
									</Button>
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</AsyncState>
		</SectionCard>
	</div>
</div>

{#if showTour}
<!-- First-visit onboarding tour. The overlay is the page's one modal, so it is a
     real dialog: click-outside or Esc closes it and focus lands on the panel. -->
<div
	class="fixed inset-0 z-50 flex items-center justify-center bg-background/95 p-4 backdrop-blur-sm"
	role="dialog"
	aria-modal="true"
	aria-label="Getting started tour"
>
	<button type="button" class="absolute inset-0 cursor-default" aria-label="Dismiss tour" onclick={tourClose}></button>
	<div class="relative z-10 max-h-[90dvh] w-full max-w-md overflow-y-auto rounded-lg border bg-card p-6">
		<div class="mb-2 flex items-center justify-between gap-2">
			<StatusBadge tone="info">Getting started · {tourStep + 1}/{tourSteps.length}</StatusBadge>
			<Button variant="secondary" size="sm" class="shrink-0" onclick={tourClose}>Skip</Button>
		</div>
		<h2 class="mb-2 text-lg font-semibold">{tourSteps[tourStep].title}</h2>
		<p class="mb-4 text-sm leading-relaxed text-muted-foreground">{tourSteps[tourStep].body}</p>
		<div class="flex justify-end gap-2">
			{#if tourSteps[tourStep].link}
				<Button href={tourSteps[tourStep].link} onclick={tourClose}>{tourSteps[tourStep].cta}</Button>
			{:else}
				<Button onclick={tourNext}>{tourSteps[tourStep].cta}</Button>
			{/if}
		</div>
		<div class="mt-4 flex justify-center gap-1.5" aria-hidden="true">
			{#each tourSteps as _, i (i)}
				<span
					class={cn(
						'h-2 rounded-full transition-all',
						i === tourStep ? 'w-[18px] bg-primary' : 'w-2 bg-border'
					)}
				></span>
			{/each}
		</div>
	</div>
</div>
{/if}
