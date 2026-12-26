<script>
	import { onDestroy } from 'svelte';
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import Markdown from '$lib/components/Markdown.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Select } from '$lib/components/ui/select/index.js';
	import { Slider } from '$lib/components/ui/slider/index.js';
	import { Input as _Input } from '$lib/components/ui/input/index.js';
	import { Tabs, TabsContent, TabsList, TabsTrigger } from '$lib/components/ui/tabs/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	const title = 'Economy Simulator';
	const sub =
		'A macro-micro model: 3 blocs, an 11-sector input-output network, and a regime layer. Everything here is MODEL OUTPUT, not observed data — fork the state, shock it, and see the distribution of outcomes before you act.';

	// ------------------------------------------------------------- constants
	// Named items arrays, as every other Select in this app uses: the root takes
	// `items` + `type`, not shadcn child composition.
	const SHOCK_TYPE_ITEMS = [
		{ value: 'absolute_delta_bps', label: 'bps delta — rates & spreads (200 = +200bp)' },
		{ value: 'percentage_change', label: '% change — prices & levels' },
		{ value: 'override_value', label: 'override — set the level' }
	];

	const TRANSMISSION_SOURCE_ITEMS = [
		{ value: 'sectors.Energy', label: 'sectors.Energy — supply chain' },
		{ value: 'markets.wti_crude_usd', label: 'markets.wti_crude_usd — supply chain' },
		{ value: 'markets.usd_cad', label: 'markets.usd_cad — FX translation' },
		{ value: 'US.policy_rate', label: 'US.policy_rate — discount rate' },
		{ value: 'US.hy_credit_spread_bps', label: 'US.hy_credit_spread_bps — discount rate' }
	];

	// One-click scenarios for the questions that actually come up. Each is a set of
	// shocks the engine understands, so a user who does not want to hand-build a shock
	// list can still run something meaningful.
	const PRESETS = [
		{
			name: 'Fed +200bp',
			note: 'A hawkish surprise. Duration-heavy sectors lose most.',
			shocks: [{ target_variable: 'US.policy_rate', shock_type: 'absolute_delta_bps', magnitude: 200 }]
		},
		{
			name: 'Oil +40%',
			note: 'A supply shock: headline inflation up, Energy revenue up, input costs everywhere.',
			shocks: [
				{
					target_variable: 'markets.wti_crude_usd',
					shock_type: 'percentage_change',
					magnitude: 40
				}
			]
		},
		{
			name: 'Credit freeze',
			note: 'The 2008 shape: HY blowout, VIX spike, growth collapse.',
			shocks: [
				{
					target_variable: 'US.hy_credit_spread_bps',
					shock_type: 'absolute_delta_bps',
					magnitude: 900
				},
				{ target_variable: 'US.output_gap', shock_type: 'absolute_delta_bps', magnitude: -4 },
				{ target_variable: 'markets.vix_index', shock_type: 'absolute_delta_bps', magnitude: 35 }
			]
		},
		{
			name: 'CAD crisis',
			note: 'Canadian housing deleveraging with a weaker loonie.',
			shocks: [
				{ target_variable: 'CA.policy_rate', shock_type: 'absolute_delta_bps', magnitude: 250 },
				{ target_variable: 'markets.usd_cad', shock_type: 'percentage_change', magnitude: 12 }
			]
		},
		{
			name: 'Easing cycle',
			note: 'The mirror of a hike: priced cuts.',
			shocks: [
				{ target_variable: 'US.policy_rate', shock_type: 'absolute_delta_bps', magnitude: -150 }
			]
		},
		{
			name: 'Energy cost spike',
			note: 'A pure input-cost shock through the supply chain, no price offset.',
			shocks: [
				{
					target_variable: 'sectors.Energy.input_cost_pressure_index',
					shock_type: 'percentage_change',
					magnitude: 60
				}
			]
		}
	];

	// ---------------------------------------------------------------- state
	let state = $state(null);
	let targets = $state(null);
	let forks = $state([]);
	let scenarios = $state([]);
	let loading = $state(true);
	let error = $state('');
	let refreshing = $state(false);
	let busyLabel = $state('');

	let shocks = $state([
		{ target_variable: 'US.policy_rate', shock_type: 'absolute_delta_bps', magnitude: 200 }
	]);
	let horizon = $state(30);
	let paths = $state(200);
	let seed = $state(7);
	let running = $state(false);
	let runError = $state('');
	let result = $state(null);
	let selectedPreset = $state('');

	let transmission = $state(null);
	let txSource = $state('sectors.Energy');
	let txDelta = $state(40);

	let report = $state(null);
	// Reports persist, so the indicator is about the LAST run rather than this session's.
	let reportHistory = $state([]);
	let reportFilter = $state('');
	let reportToolCalls = $state(30);
	// The session opened for the run in flight, and the poll that keeps the list fresh. Both are
	// needed to show progress: the id arrives with the response, which is exactly when it is least
	// useful, so the list is polled instead.
	let liveSessionId = $state('');
	let reportPoll = null;
	let reportFocus = $state('');
	let reportRunning = $state(false);
	let reportError = $state('');
	let reportMode = $state('llm');

	// ------------------------------------------------------------- derived
	const meta = $derived(state?.model_metadata || null);
	const regime = $derived(state?.regime || '');
	const regimeProbs = $derived(
		Object.entries(state?.regime_probabilities || {}).sort((a, b) => b[1] - a[1])
	);
	const findings = $derived(state?.anomalies || []);
	const macro = $derived(state?.macro || {});
	const blocs = $derived(Object.keys(macro).sort());
	const us = $derived(macro.US || null);
	const ca = $derived(macro.CA || null);
	const markets = $derived(state?.markets || null);
	const sectors = $derived(state?.sectors || {});
	const sectorRows = $derived(
		Object.entries(sectors)
			.map(([name, s]) => ({ name, ...s }))
			.sort((a, b) => (b.valuation_gap_pct ?? 0) - (a.valuation_gap_pct ?? 0))
	);
	const targetItems = $derived(
		targets
			? [
					...(targets.targets?.bloc || []),
					...(targets.targets?.market || []),
					...(targets.targets?.sector || []),
					...(targets.targets?.block || [])
				].map((t) => ({ value: t.target, label: `${t.label}  (${t.target})` }))
			: []
	);
	const filteredTargets = $derived(
		reportFilter.trim()
			? targetItems.filter((t) =>
					(t.label + ' ' + t.value).toLowerCase().includes(reportFilter.trim().toLowerCase())
				)
			: targetItems
	);
	const lastReport = $derived(reportHistory[0] || null);

	// The engine's target vocabulary, straight from the API so it cannot drift from the engine.
	const targetCounts = $derived(targets?.counts || {});
	const targetTotal = $derived(
		(targetCounts.bloc || 0) + (targetCounts.market || 0) + (targetCounts.sector || 0)
	);
	const targetBreakdown = $derived(
		[
			{ key: 'bloc', n: targetCounts.bloc || 0, what: 'blocs x macro fields' },
			{ key: 'market', n: targetCounts.market || 0, what: 'commodities, FX, vol' },
			{ key: 'sector', n: targetCounts.sector || 0, what: 'sectors x company fields' },
			{ key: 'block', n: targetCounts.block || 0, what: 'banking, housing, fiscal, expectations, external, climate, firms' }
		].filter((x) => x.n > 0)
	);
	const filtering = $derived(!!reportFilter.trim());

	const resultHorizons = $derived(
		result
			? Object.keys(result.horizons || {})
					.filter((k) => /^\d+$/.test(k))
					.map(Number)
					.sort((a, b) => a - b)
			: []
	);
	// `curve` is a flat {tenor_3m: ...} map on the bloc, not a nested object.
	const curveTenors = $derived(
		us?.yield_curve ? Object.keys(us.yield_curve).filter((k) => k.startsWith('tenor_')) : []
	);

	// The bloc fields worth showing side by side, with units and a plain-English hint.
	const BLOC_ROWS = [
		['policy_rate', 'Policy rate', '%', 'the central bank rate'],
		['cpi_core_yoy', 'Core inflation', '%', 'ex food & energy'],
		['cpi_headline_yoy', 'Headline inflation', '%', ''],
		['output_gap', 'Output gap', 'pp', 'actual less potential'],
		['gdp_growth_yoy', 'GDP growth', '%', ''],
		['unemployment_rate', 'Unemployment', '%', ''],
		['wage_growth_yoy', 'Wage growth', '%', ''],
		['ig_credit_spread_bps', 'IG spread', 'bp', 'investment grade'],
		['hy_credit_spread_bps', 'HY spread', 'bp', 'high yield — the fastest stress channel'],
		['consumer_sentiment_index', 'Consumer sentiment', '', ''],
		['pmi_manufacturing', 'PMI manufacturing', '', '50 = neutral'],
		['pmi_services', 'PMI services', '', '50 = neutral'],
		['primary_deficit_pct_gdp', 'Primary deficit', '% GDP', ''],
		['policy_rate_vol_bps', 'Rate vol', 'bp', 'uncertainty about the path']
	];

	const RESULT_ROWS = [
		['policy_rate_us', 'US policy rate'],
		['policy_rate_ca', 'CA policy rate'],
		['cpi_core_us', 'US core CPI'],
		['output_gap_us', 'US output gap'],
		['hy_spread_us', 'US HY spread'],
		['curve_10y_us', 'US 10Y'],
		['spread_10y2y_us', 'US 10y-2y'],
		['wti', 'WTI'],
		['usd_cad', 'USD/CAD']
	];

	// -------------------------------------------------------------- loading
	async function loadAll() {
		error = '';
		loading = true;
		try {
			const [s, t] = await Promise.all([api.econ.state('full_macro'), api.econ.targets()]);
			state = s;
			targets = t;
		} catch (e) {
			error = e.message || 'Could not load the economic state.';
			state = null;
		} finally {
			loading = false;
		}
		// Secondary, awaited separately so a slow or failing list cannot blank the page.
		try {
			forks = (await api.econ.forks(20)).forks || [];
		} catch {
			forks = [];
		}
		try {
			// Economy reports are agent sessions of kind "economy".
			const res = await api.agent.sessions();
			reportHistory = (res.sessions || []).filter((x) => x.kind === 'economy');
		} catch {
			reportHistory = [];
		}
		try {
			const st = await api.econ.reportSettings();
			reportToolCalls = st.max_tool_calls ?? 30;
		} catch {
			reportToolCalls = 30;
		}
		try {
			scenarios = (await api.econ.scenarios()).scenarios || [];
		} catch {
			scenarios = [];
		}
	}

	async function refreshState() {
		refreshing = true;
		busyLabel = 'Re-deriving the state from cached calibration…';
		try {
			const out = await api.econ.refreshState(false);
			state = out.state;
		} catch (e) {
			error = e.message || 'Refresh failed.';
		} finally {
			refreshing = false;
			busyLabel = '';
		}
	}

	function applyPreset(p) {
		selectedPreset = p.name;
		shocks = p.shocks.map((s) => ({ ...s }));
	}

	function addShock() {
		shocks = [
			...shocks,
			{ target_variable: 'markets.wti_crude_usd', shock_type: 'percentage_change', magnitude: 20 }
		];
	}

	function removeShock(i) {
		shocks = shocks.filter((_, idx) => idx !== i);
	}

	async function runScenario() {
		runError = '';
		running = true;
		busyLabel = `Rolling ${paths} paths over ${horizon} days…`;
		try {
			result = await api.econ.scenario({
				scenario_name: selectedPreset || 'interactive',
				horizon_days: Number(horizon),
				monte_carlo_paths: Number(paths),
				seed: Number(seed),
				shocks: shocks
					.filter((s) => s.target_variable && s.magnitude !== '' && s.magnitude != null)
					.map((s) => ({
						target_variable: s.target_variable,
						shock_type: s.shock_type,
						magnitude: Number(s.magnitude)
					}))
			});
			try {
				forks = (await api.econ.forks(20)).forks || [];
			} catch {
				/* cosmetic */
			}
		} catch (e) {
			runError = e.message || 'The scenario failed to run.';
			result = null;
		} finally {
			running = false;
			busyLabel = '';
		}
	}

	async function runTransmission() {
		transmission = null;
		busyLabel = 'Tracing transmission…';
		try {
			transmission = await api.econ.transmission(txSource, Number(txDelta));
		} catch (e) {
			runError = e.message || 'Transmission trace failed.';
		} finally {
			busyLabel = '';
		}
	}

	async function runReport(mode) {
		reportError = '';
		reportRunning = true;
		reportMode = mode;
		liveSessionId = '';
		startReportPolling();
		busyLabel =
			mode === 'deterministic'
				? 'Building the deterministic briefing…'
				: 'Investigating: the model is running scenarios and writing up…';
		try {
			report = await api.econ.report({
				focus: reportFocus,
				deterministic_only: mode === 'deterministic',
				max_rounds: 6
			});
			if (report && report.ok === false && report.error) reportError = report.error;
		} catch (e) {
			reportError = e.message || 'The report could not be produced.';
			report = null;
		} finally {
			reportRunning = false;
			busyLabel = '';
			liveSessionId = report?.session_id || '';
			await refreshReportList();
			stopReportPolling();
		}
	}

	function loadFork(id) {
		busyLabel = 'Loading the stored scenario…';
		api.econ
			.fork(id)
			.then((row) => {
				result = row.result || null;
			})
			.catch((e) => {
				runError = e.message || 'Could not load that fork.';
			})
			.finally(() => {
				busyLabel = '';
			});
	}

	// ----------------------------------------------------------- formatting
	function tone(severity) {
		if (severity === 'critical') return 'loss';
		if (severity === 'warning') return 'warn';
		return 'muted';
	}

	function pct(v, digits = 2) {
		if (v == null || Number.isNaN(v)) return '—';
		return `${v > 0 ? '+' : ''}${Number(v).toFixed(digits)}%`;
	}

	function num(v, digits = 2) {
		if (v == null || Number.isNaN(v)) return '—';
		return Number(v).toFixed(digits);
	}

	function bool(v) {
		return v ? 'yes' : 'no';
	}

	function horizonRow(h) {
		return result?.horizons?.[String(h)] || result?.horizons?.[h] || null;
	}

	function sectorReturn(name, h) {
		const row = horizonRow(h);
		const base = result?.baseline_sector_prices?.[name];
		const p50 = row?.sectors?.[name]?.p50;
		if (!base || p50 == null) return null;
		return (p50 / base - 1) * 100;
	}

	async function refreshReportList() {
		try {
			const res = await api.agent.sessions();
			reportHistory = (res.sessions || []).filter((x) => x.kind === 'economy');
			if (!liveSessionId && reportHistory.length) liveSessionId = '';
		} catch {
			/* the list is a convenience; a failure must not disturb the page */
		}
	}

	function startReportPolling() {
		stopReportPolling();
		// Every 4s: often enough to feel live, rarely enough not to hammer the endpoint.
		reportPoll = setInterval(refreshReportList, 4000);
	}

	function stopReportPolling() {
		if (reportPoll) {
			clearInterval(reportPoll);
			reportPoll = null;
		}
	}

	function useTarget(path, index = 0) {
		if (!shocks.length) addShock();
		const i = Math.min(index, shocks.length - 1);
		shocks[i] = { ...shocks[i], target_variable: path };
		shocks = [...shocks];
	}

	function fmtWhen(ts) {
		if (!ts) return '';
		const d = new Date(Number(ts) * 1000);
		if (Number.isNaN(d.getTime())) return '';
		return d.toLocaleString(undefined, {
			month: 'short',
			day: '2-digit',
			hour: '2-digit',
			minute: '2-digit'
		});
	}

	function ago(ts) {
		if (!ts) return '';
		const secs = Date.now() / 1000 - Number(ts);
		if (secs < 60) return 'just now';
		if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
		if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
		return `${Math.floor(secs / 86400)}d ago`;
	}

	function reportElapsed(r) {
		const calls = r?.econ?.tool_calls;
		return calls == null ? '' : `${calls} tool calls`;
	}

	function curveOf(bloc) {
		return bloc?.yield_curve || {};
	}

	// A poll left running after navigation would keep fetching for a page nobody is on.
	onDestroy(stopReportPolling);

	loadAll();
</script>

<PageHeader {title} description={sub}>
	{#snippet actions()}
		<Button variant="outline" onclick={() => goto('/economy/lab')}>Scenario Lab</Button>
		<Button onclick={refreshState} disabled={refreshing || loading}>
			{refreshing ? 'Refreshing…' : 'Re-derive state'}
		</Button>
	{/snippet}
</PageHeader>

{#if busyLabel}
	<p class="mb-3 text-sm text-muted-foreground" data-busy="1">{busyLabel}</p>
{/if}

<div class="space-y-6">
	<AsyncState loading={loading} error={error} retry={loadAll} emptyWhen={!state}>
		{#snippet empty()}
			<EmptyState
				title="No economic state available"
				description="The simulator could not derive a state. Retry, or check the backend logs."
			/>
		{/snippet}

		{#if meta}
			<div class="mb-4 flex flex-wrap items-center gap-2">
				<StatusBadge tone="info">simulated — not observed data</StatusBadge>
				<StatusBadge tone={meta.calibrated ? 'gain' : 'warn'}>
					{meta.calibrated
						? `calibrated ${meta.calibration_as_of || ''}`
						: 'neutral anchors (not calibrated)'}
				</StatusBadge>
				<StatusBadge tone="muted">source: {meta.source}</StatusBadge>
				<StatusBadge tone="muted">model {meta.model_version}</StatusBadge>
				{#if state?.sim_date}
					<StatusBadge tone="muted">sim date {state.sim_date}</StatusBadge>
				{/if}
			</div>
			{#if !meta.calibrated && meta.missing_anchors?.length}
				<p class="mb-4 text-sm text-muted-foreground">
					Not anchored to live data for: {meta.missing_anchors.slice(0, 8).join(', ')}{meta.missing_anchors
						.length > 8
						? ` (+${meta.missing_anchors.length - 8} more)`
						: ''}. Levels are illustrative; relative
					changes are the signal. Press “Re-derive state” to fetch live anchors (takes about a
					minute, then caches for six hours).
				</p>
			{/if}
		{/if}

		<!-- ============================================ headline tiles -->
		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<StatCard
				label="Regime"
				value={regime}
				hint={`conviction ${num((state?.regime_confidence ?? 0) * 100, 0)}%`}
			/>
			<StatCard
				label="US policy rate"
				value={us ? `${num(us.policy_rate)}%` : '—'}
				hint={us ? `real ${num(us.policy_rate - us.cpi_core_yoy)}%${us.at_zero_lower_bound ? ' · at ZLB' : ''}` : ''}
			/>
			<StatCard
				label="US core CPI"
				value={us ? `${num(us.cpi_core_yoy)}%` : '—'}
				hint={us ? `headline ${num(us.cpi_headline_yoy)}%` : ''}
			/>
			<StatCard
				label="US HY spread"
				value={us ? `${num(us.hy_credit_spread_bps, 0)} bp` : '—'}
				hint={us ? `IG ${num(us.ig_credit_spread_bps, 0)} bp` : ''}
			/>
		</div>

		<!-- ================================================ economy report -->
		<SectionCard
			title="Economy report"
			description="The model investigates the simulator with its own tools — running scenarios, tracing shocks, comparing paths — and writes up what it found. Reports open on their own page so they do not crowd the controls here."
		>
			<div class="flex flex-wrap items-end gap-3">
				<div class="grid flex-1 gap-2" style="min-width: 18rem">
					<Label for="report-focus">Focus (optional)</Label>
					<Input
						id="report-focus"
						bind:value={reportFocus}
						placeholder="e.g. the Canadian consumer, or energy input costs"
					/>
				</div>
				<Button onclick={() => runReport('llm')} disabled={reportRunning}>
					{reportRunning && reportMode === 'llm' ? 'Investigating…' : 'Write report'}
				</Button>
				<Button variant="outline" onclick={() => runReport('deterministic')} disabled={reportRunning}>
					Briefing only
				</Button>
				<Button variant="ghost" onclick={() => goto('/economy/reports')}>
					All reports ({reportHistory.length})
				</Button>
			</div>
			<p class="mt-2 text-xs text-muted-foreground">
				“Write report” uses the configured LLM and may take a couple of minutes — it runs real
				Monte Carlo scenarios. Budget: <span class="tnum">{reportToolCalls}</span> tool calls
				(change it in Settings). “Briefing only” is instant and needs no provider.
			</p>

			{#if reportError}
				<div class="mt-3 rounded-md border border-border p-3">
					<p class="text-sm text-warn">{reportError}</p>
					{#if report}
						<p class="mt-1 text-xs text-muted-foreground">
							The deterministic briefing is shown below instead.
						</p>
					{/if}
				</div>
			{/if}

			{#if reportRunning}
				<div class="mt-4 flex items-center gap-3 rounded-md border border-primary/40 bg-primary/5 p-3">
					<span class="size-2 animate-pulse rounded-full bg-primary"></span>
					<div>
						<p class="text-sm">
							{reportMode === 'deterministic'
								? 'Building the deterministic briefing…'
								: 'Investigating — the model is running scenarios and writing up.'}
						</p>
						<p class="mt-0.5 text-xs text-muted-foreground">
							{reportMode === 'deterministic'
								? 'No model call, no network — this normally takes well under a second.'
								: `Up to ${reportToolCalls} tool calls. The session is filed as it runs, so it is
								   already visible on the Research page.`}
						</p>
						{#if reportMode !== 'deterministic'}
							{#if liveSessionId}
								<StatusBadge tone="info">session {liveSessionId}</StatusBadge>
							{:else}
								<span class="mt-1 block text-xs text-muted-foreground">opening a session…</span>
							{/if}
						{/if}
					</div>
				</div>
			{/if}

			{#if report && !reportRunning}
				<!-- READY indicator: when it ran, what it cost, and how to read it. -->
				<div class="mt-4 rounded-md border border-border p-3">
					<div class="flex flex-wrap items-center gap-2">
						<StatusBadge tone={report.ok ? 'gain' : 'warn'}>
							{report.mode === 'deterministic'
								? 'briefing ready'
								: report.ok
									? 'report written'
									: 'fallback'}
						</StatusBadge>
						<span class="text-sm">
							{fmtWhen(report.finished_at || Date.now() / 1000)}
							<span class="text-muted-foreground">
								· {ago(report.finished_at || Date.now() / 1000)}
							</span>
						</span>
						{#if report.rounds}
							<StatusBadge tone="muted">{report.rounds} rounds</StatusBadge>
						{/if}
						{#if report.tool_call_count != null}
							<StatusBadge tone="muted">
								{report.tool_call_count}/{report.tool_call_budget ?? reportToolCalls} tool calls
							</StatusBadge>
						{/if}
						{#if report.elapsed_ms}
							<StatusBadge tone="muted">{num(report.elapsed_ms / 1000, 1)}s</StatusBadge>
						{/if}
						{#if report.session_id}
							<Button variant="outline" size="sm" onclick={() => goto('/economy/reports')}>
								Read the full report
							</Button>
						{:else if report.mode !== 'deterministic'}
							<Button variant="outline" size="sm" onclick={() => goto('/economy/reports')}>
								All reports
							</Button>
						{/if}
					</div>

					<!-- The deterministic briefing is short: show it here rather than making the
					     user open another page for 300 characters. It was being returned and then
					     hidden by a `!report.ok` condition, which is why the button looked dead. -->
					{#if report.mode === 'deterministic'}
						{#if report.title}
							<h4 class="mt-3 text-sm font-semibold">{report.title}</h4>
						{/if}
						<div class="mt-2 max-w-[78ch]">
							<Markdown content={report.report_md || '_No briefing text was produced._'} />
						</div>
						{#if report.suggested_experiments?.length}
							<p class="mt-3 text-xs text-muted-foreground">
								Suggested scenarios:
								{report.suggested_experiments.join(' · ')}
							</p>
						{/if}
					{:else if report.error}
						<p class="mt-2 text-xs text-muted-foreground">{report.error}</p>
					{:else}
						<p class="mt-2 text-xs text-muted-foreground">
							The report is {report.report_md ? report.report_md.split(/\s+/).length : 0} words and is
							filed on its own page with the tool calls behind it.
						</p>
					{/if}
				</div>
			{/if}

			{#if !report && !reportRunning}
				{#if lastReport}
					<!-- A previous run exists in the archive but not in this page's state. -->
					<div class="mt-4 flex flex-wrap items-center gap-2 rounded-md border border-border p-3">
						<StatusBadge tone="muted">last run</StatusBadge>
						<span class="text-sm">{fmtWhen(lastReport.created_at)}</span>
						<span class="text-xs text-muted-foreground">{ago(lastReport.created_at)}</span>
						{#if lastReport.runs}
							<StatusBadge tone="muted">{lastReport.runs} tool calls</StatusBadge>
						{/if}
						<Button variant="outline" size="sm" onclick={() => goto('/economy/reports')}>
							Read it
						</Button>
					</div>
				{:else}
					<p class="mt-4 text-sm text-muted-foreground">
						No report has been written yet. “Write report” investigates with the simulator's tools
						and files the result; “Briefing only” gives you the deterministic findings immediately.
					</p>
				{/if}
			{/if}

		</SectionCard>

		<!-- ============================================= US vs Canada -->
		<SectionCard
			title="The economy, bloc by bloc"
			description="The three modelled blocs side by side. The US–Canada pair matters most: they share a border, a currency pair and a supply chain, so a divergence in policy or inflation is a tradable signal rather than trivia."
		>
			<Tabs defaultValue="compare">
				<TabsList>
					<TabsTrigger value="compare">US vs Canada</TabsTrigger>
					<TabsTrigger value="curves">Yield curves</TabsTrigger>
					<TabsTrigger value="markets">FX &amp; commodities</TabsTrigger>
					<TabsTrigger value="sectors">Sectors</TabsTrigger>
				</TabsList>

				<TabsContent value="compare">
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Variable</TableHead>
									{#each blocs as b (b)}
										<TableHead class="text-right">{b}</TableHead>
									{/each}
									{#if us && ca}
										<TableHead class="text-right">US − CA</TableHead>
									{/if}
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each BLOC_ROWS as [key, label, unit, hint] (key)}
									<TableRow>
										<TableCell>
											{label}
											{#if unit}<span class="ml-1 text-xs text-muted-foreground">{unit}</span>{/if}
											{#if hint}
												<div class="text-xs text-muted-foreground">{hint}</div>
											{/if}
										</TableCell>
										{#each blocs as b (b)}
											<TableCell class="text-right">{num(macro[b]?.[key], 2)}</TableCell>
										{/each}
										{#if us && ca}
											<TableCell class="text-right text-muted-foreground">
												{pct((us[key] ?? 0) - (ca[key] ?? 0), 2)}
											</TableCell>
										{/if}
									</TableRow>
								{/each}
								<TableRow>
									<TableCell>At zero lower bound</TableCell>
									{#each blocs as b (b)}
										<TableCell class="text-right">{bool(macro[b]?.at_zero_lower_bound)}</TableCell>
									{/each}
									{#if us && ca}<TableCell />{/if}
								</TableRow>
							</TableBody>
						</Table>
					</div>
					{#if us && ca}
						<div class="mt-4 grid gap-3 sm:grid-cols-2">
							<div class="rounded-md border border-border p-3">
								<p class="text-sm font-medium">Policy stance</p>
								<p class="mt-1 text-sm text-muted-foreground">
									US real rate {num(us.policy_rate - us.cpi_core_yoy)}% vs Canada {num(ca.policy_rate - ca.cpi_core_yoy)}%.
									The gap of {num((us.policy_rate - us.cpi_core_yoy) - (ca.policy_rate - ca.cpi_core_yoy))}pp
									is what the model feeds into the carry anchor for USD/CAD.
								</p>
							</div>
							<div class="rounded-md border border-border p-3">
								<p class="text-sm font-medium">Credit</p>
								<p class="mt-1 text-sm text-muted-foreground">
									US HY {num(us.hy_credit_spread_bps, 0)}bp vs Canada {num(ca.hy_credit_spread_bps, 0)}bp
									({num(us.hy_credit_spread_bps - ca.hy_credit_spread_bps, 0)}bp apart). Credit
									velocity, not the level, is the model's leading stress signal.
								</p>
							</div>
						</div>
					{/if}
				</TabsContent>

				<TabsContent value="curves">
					<div class="grid gap-6 sm:grid-cols-2 lg:grid-cols-3">
						{#each blocs as b (b)}
							{@const c = curveOf(macro[b])}
							<div>
								<p class="mb-2 text-sm font-medium">
									{b}
									{#if macro[b]?.yield_curve}
										<span class="ml-2 text-muted-foreground">
											10y-2y {num(macro[b].yield_curve.tenor_10y - macro[b].yield_curve.tenor_2y)}pp
										</span>
									{/if}
								</p>
								<div class="space-y-1 text-sm">
									{#each curveTenors as t (t)}
										<div class="flex justify-between border-b border-border py-1">
											<span class="text-muted-foreground">{t.replace('tenor_', '').toUpperCase()}</span>
											<span>{num(c[t])}%</span>
										</div>
									{/each}
								</div>
								{#if macro[b]?.yield_curve}
									{@const s = macro[b].yield_curve.tenor_10y - macro[b].yield_curve.tenor_2y}
									<p class="mt-2 text-xs {s < 0 ? 'text-loss' : 'text-gain'}">
										{s < 0 ? 'Inverted' : 'Positively sloped'} — the model reads this as policy
										{s < 0 ? 'restrictive relative to what the economy needs' : 'accommodative or neutral'}.
									</p>
								{/if}
							</div>
						{/each}
					</div>
				</TabsContent>

				<TabsContent value="markets">
					{#if markets}
						<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard label="WTI crude" value={`$${num(markets.wti_crude_usd)}`} hint="feeds headline CPI and every sector's cost base" />
							<StatCard label="Gold" value={`$${num(markets.gold_oz_usd, 0)}`} hint="per ounce" />
							<StatCard label="Copper" value={`$${num(markets.copper_ton_usd, 0)}`} hint="per tonne — the growth proxy" />
							<StatCard label="USD/CAD" value={num(markets.usd_cad, 4)} hint="the model's FX pair" />
							<StatCard label="DXY" value={num(markets.dxy_index)} hint="dollar index" />
							<StatCard label="VIX" value={num(markets.vix_index)} hint="equity volatility" />
							<StatCard
								label="Systemic liquidity"
								value={num(markets.systemic_liquidity_index)}
								hint="1.0 = normal; above 2 = acute funding stress"
							/>
						</div>
					{/if}
				</TabsContent>

				<TabsContent value="sectors">
					<p class="mb-3 text-sm text-muted-foreground">
						Sorted by the model's own valuation gap: positive means the simulated price sits above
						the model's fair value. A ranking, not a recommendation.
					</p>
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Sector</TableHead>
									<TableHead class="text-right">Price idx</TableHead>
									<TableHead class="text-right">Valuation gap</TableHead>
									<TableHead class="text-right">Margin</TableHead>
									<TableHead class="text-right">EPS growth</TableHead>
									<TableHead class="text-right">Fair P/E</TableHead>
									<TableHead class="text-right">Coverage</TableHead>
									<TableHead class="text-right">Capacity</TableHead>
									<TableHead class="text-right">Input cost</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each sectorRows as s (s.name)}
									<TableRow>
										<TableCell>
											{s.name}
											<div class="text-xs text-muted-foreground">
												pricing power {num(s.pricing_power_score, 2)}
											</div>
										</TableCell>
										<TableCell class="text-right">{num(s.market_price_index, 1)}</TableCell>
										<TableCell
											class={`text-right ${(s.valuation_gap_pct ?? 0) > 0 ? 'text-loss' : 'text-gain'}`}
										>
											{pct(s.valuation_gap_pct, 1)}
										</TableCell>
										<TableCell class="text-right">{num(s.ebitda_margin_ttm, 1)}%</TableCell>
										<TableCell class="text-right">{pct(s.forward_eps_growth_est, 1)}</TableCell>
										<TableCell class="text-right">{num(s.fair_value_multiple_pe, 1)}</TableCell>
										<TableCell class="text-right">{num(s.debt_service_coverage_ratio, 1)}x</TableCell>
										<TableCell class="text-right">{num(s.capacity_utilization, 0)}%</TableCell>
										<TableCell class="text-right">{num(s.input_cost_pressure_index, 2)}</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				</TabsContent>
			</Tabs>
		</SectionCard>

		<SectionCard
			title="Structural blocks"
			description="The v3 model is not only the macro bloc: banking, housing, fiscal, expectations, external, climate and firm heterogeneity all feed the path."
		>
			<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
				<StatCard
					label="Banking"
					value={`${num(state.blocks?.banking?.US?.credit_growth_yoy, 1)}% credit`}
					detail={`capital ${num(state.blocks?.banking?.US?.capital_ratio, 1)}% · standards ${num(state.blocks?.banking?.US?.lending_standards, 0)} · NPL ${num(state.blocks?.banking?.US?.npl_rate, 1)}%`}
				/>
				<StatCard
					label="Housing"
					value={num(state.blocks?.housing?.US?.price_index, 1)}
					detail={`mortgage ${num(state.blocks?.housing?.US?.mortgage_rate, 2)}% · growth ${num(state.blocks?.housing?.US?.price_growth_yoy, 1)}%`}
				/>
				<StatCard
					label="Fiscal"
					value={`${num(state.blocks?.fiscal?.US?.debt_pct_gdp, 0)}% debt`}
					detail={`deficit ${num(state.blocks?.fiscal?.US?.primary_deficit, 1)}% · impulse ${num(state.blocks?.fiscal?.US?.fiscal_impulse, 2)}`}
				/>
				<StatCard
					label="Expectations"
					value={`${num(state.blocks?.expectations?.US?.inflation_expectations, 2)}%`}
					detail={`credibility ${num(state.blocks?.expectations?.US?.credibility, 2)}`}
				/>
				<StatCard
					label="External"
					value={`${num(state.blocks?.external?.US?.net_exports_pct_gdp, 1)}%`}
					detail={`terms ${num(state.blocks?.external?.US?.terms_of_trade, 0)} · partners ${num(state.blocks?.external?.US?.partner_growth, 1)}%`}
				/>
				<StatCard
					label="Climate"
					value={`$${num(state.blocks?.climate?.GLOBAL?.carbon_price, 0)}`}
					detail={`renewables ${num((state.blocks?.climate?.GLOBAL?.renewable_share || 0) * 100, 1)}% · cost ${num(state.blocks?.climate?.GLOBAL?.carbon_cost_pct, 2)}%`}
				/>
				<StatCard
					label="Small firms"
					value={num(state.blocks?.firms?.GLOBAL?.small_credit_access, 0)}
					detail={`margin ${num(state.blocks?.firms?.GLOBAL?.small_margin, 1)}% · large ${num(state.blocks?.firms?.GLOBAL?.large_margin, 1)}%`}
				/>
			</div>
		</SectionCard>
		<SectionCard
			title="Anomaly detector"
			description="Deterministic — computed without a language model. Thresholds are set to be notable, so a quiet reading is informative rather than a bug."
		>
			{#if !findings.length}
				<EmptyState
					title="No threshold breached"
					description="The model reports no dislocation to act on. That is a finding, not a gap."
				/>
			{:else}
				<div class="space-y-2">
					{#each findings as f (f.kind + f.subject)}
						<div class="flex items-start gap-3 rounded-md border border-border p-3">
							<StatusBadge tone={tone(f.severity)}>{f.severity}</StatusBadge>
							<div class="min-w-0">
								<p class="text-sm">{f.message}</p>
								<p class="mt-1 text-xs text-muted-foreground">
									{f.kind} · {f.subject}{f.value == null ? '' : ` · ${num(f.value, 3)}`}
								</p>
							</div>
						</div>
					{/each}
				</div>
			{/if}
		</SectionCard>

		<!-- ============================================== fork and shock -->
		<SectionCard
			title="Fork and shock"
			description="Runs Monte Carlo paths from a copy of the state. The canonical timeline is never modified, and the same seed replays exactly."
		>
			<div class="mb-4">
				<Label>Quick scenarios</Label>
				<div class="mt-2 flex flex-wrap gap-2">
					{#each PRESETS as p (p.name)}
						<Button
							variant={selectedPreset === p.name ? 'default' : 'outline'}
							size="sm"
							onclick={() => applyPreset(p)}
							title={p.note}
						>
							{p.name}
						</Button>
					{/each}
					<Button
						variant="ghost"
						size="sm"
						onclick={() => {
							selectedPreset = '';
							shocks = [];
						}}
					>
						Clear
					</Button>
				</div>
				{#if selectedPreset}
					<p class="mt-2 text-xs text-muted-foreground">
						{PRESETS.find((p) => p.name === selectedPreset)?.note}
					</p>
				{/if}
			</div>

			<div class="space-y-3">
				<div class="grid gap-2 rounded-md border border-border bg-muted/30 p-3">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<Label for="target-filter">Filter the shock targets</Label>
						<span class="text-xs text-muted-foreground">
							<span class="tnum font-medium text-foreground">{targetTotal}</span> targets the engine
							accepts
						</span>
					</div>
					<Input
						id="target-filter"
						bind:value={reportFilter}
						placeholder="narrow by name — e.g. credit, energy, policy, cpi"
					/>
					<p class="text-xs text-muted-foreground">
						The <span class="tnum">{targetTotal}</span> are every variable a scenario can shock, taken
						from the engine itself:
						{#each targetBreakdown as b, i (b.key)}
							<span class="whitespace-nowrap"
								>{i > 0 ? ' · ' : ''}<span class="tnum font-medium text-foreground">{b.n}</span>
								{b.key} ({b.what})</span
							>
						{/each}. Matching is a case-insensitive substring over the display name and the full
						dotted path, so “energy” finds all five <code class="rounded bg-muted px-1">sectors.Energy.*</code>
						fields and “credit” finds every <code class="rounded bg-muted px-1">*_credit_spread_bps</code>.
					</p>

					{#if filtering}
						<div class="mt-1">
							<div class="flex flex-wrap items-center gap-2">
								<StatusBadge tone={filteredTargets.length ? 'info' : 'warn'}>
									{filteredTargets.length} of {targetTotal} match “{reportFilter.trim()}”
								</StatusBadge>
								<Button variant="ghost" size="sm" onclick={() => (reportFilter = '')}>
									Clear filter
								</Button>
							</div>
							{#if filteredTargets.length}
								<p class="mt-2 text-xs text-muted-foreground">
									Click one to set it as the first shock's target:
								</p>
								<div class="mt-1.5 flex flex-wrap gap-1.5">
									{#each filteredTargets.slice(0, 40) as t (t.value)}
										<button
											type="button"
											class="rounded-md border border-border bg-background px-2 py-1 text-left font-mono text-[11px] leading-tight transition-colors hover:border-primary hover:bg-muted"
											onclick={() => useTarget(t.value)}
											title={t.label}
										>
											{t.value}
										</button>
									{/each}
								</div>
								{#if filteredTargets.length > 40}
									<p class="mt-1 text-xs text-muted-foreground">
										…and {filteredTargets.length - 40} more — narrow the filter to see them.
									</p>
								{/if}
							{:else}
								<p class="mt-2 text-xs text-muted-foreground">
									Nothing matches that. Try a scope (<code class="rounded bg-muted px-1">US</code>,
									<code class="rounded bg-muted px-1">CA</code>,
									<code class="rounded bg-muted px-1">sectors</code>), a sector name, or a field like
									<code class="rounded bg-muted px-1">policy_rate</code>.
								</p>
							{/if}
						</div>
					{/if}
				</div>

				{#each shocks as s, i (i)}
					<div class="grid gap-3 sm:grid-cols-[1fr_1fr_auto_auto] sm:items-end">
						<div class="grid gap-2">
							<Label for={`shock-target-${i}`}>Target variable</Label>
							<Select type="single" items={filteredTargets} bind:value={s.target_variable} />
						</div>
						<div class="grid gap-2">
							<Label for={`shock-type-${i}`}>Shock type</Label>
							<Select type="single" items={SHOCK_TYPE_ITEMS} bind:value={s.shock_type} />
						</div>
						<div class="grid gap-2" style="min-width: 12rem">
							<Label for={`shock-mag-${i}`}>
								Magnitude — <span class="tnum">{s.magnitude}</span>
							</Label>
							<Slider
								type="single"
								min={s.shock_type === 'percentage_change' ? -60 : -1000}
								max={s.shock_type === 'percentage_change' ? 60 : 1000}
								step={s.shock_type === 'percentage_change' ? 1 : 10}
								bind:value={s.magnitude}
							/>
							<Input id={`shock-mag-${i}`} type="number" bind:value={s.magnitude} class="tnum w-32" />
						</div>
						<Button variant="outline" onclick={() => removeShock(i)}>Remove</Button>
					</div>
				{/each}

				<div class="grid gap-4 sm:grid-cols-3">
					<div class="grid gap-2">
						<Label for="sc-horizon">
							Horizon — <span class="tnum">{horizon}</span> trading days
						</Label>
						<Slider type="single" min={1} max={252} step={1} bind:value={horizon} />
						<Input id="sc-horizon" type="number" bind:value={horizon} min="1" max="252" class="tnum" />
					</div>
					<div class="grid gap-2">
						<Label for="sc-paths">
							Monte Carlo paths — <span class="tnum">{paths}</span>
						</Label>
						<Slider type="single" min={10} max={1000} step={10} bind:value={paths} />
						<Input id="sc-paths" type="number" bind:value={paths} min="1" max="1000" class="tnum" />
					</div>
					<div class="grid gap-2">
						<Label for="sc-seed">Seed</Label>
						<Input id="sc-seed" type="number" bind:value={seed} class="tnum" />
						<p class="text-xs text-muted-foreground">
							The same seed replays the same paths exactly.
						</p>
					</div>
				</div>

				<div class="flex flex-wrap items-center gap-3">
					<Button onclick={runScenario} disabled={running}>{running ? 'Running…' : 'Run scenario'}</Button>
					<Button variant="outline" onclick={addShock}>Add shock</Button>
					<StatusBadge tone="muted">
						{targetItems.length} targets · bps for rates and spreads
					</StatusBadge>
				</div>
				{#if runError}
					<p class="text-sm text-destructive">{runError}</p>
				{/if}
			</div>
		</SectionCard>

		<!-- ========================================== scenario result -->
		{#if result}
			<SectionCard
				title="Scenario result"
				description={`fork ${result.fork_id} · ${result.n_paths} paths · seed ${result.seed} · ${num(result.elapsed_ms, 0)} ms`}
			>
				<div class="mb-4 flex flex-wrap items-center gap-2">
					{#if result.regime_shift}
						<StatusBadge tone="info">
							largest regime move: {result.regime_shift.largest_increase}
							{result.regime_shift.largest_increase_pp > 0 ? '+' : ''}{num(
								result.regime_shift.largest_increase_pp,
								1
							)}pp
						</StatusBadge>
					{/if}
					{#each Object.entries(result.regime_probabilities || {}) as [r, p] (r)}
						<StatusBadge tone="muted">{r} {num(p * 100, 0)}%</StatusBadge>
					{/each}
				</div>

				{#each resultHorizons as h (h)}
					{@const row = horizonRow(h)}
					<h4 class="mb-2 mt-5 text-sm font-medium">Day {h}</h4>
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Variable</TableHead>
									<TableHead class="text-right">5th percentile</TableHead>
									<TableHead class="text-right">Median</TableHead>
									<TableHead class="text-right">95th percentile</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each RESULT_ROWS as [key, label] (key)}
									{@const q = row?.[key]}
									<TableRow>
										<TableCell>{label}</TableCell>
										<TableCell class="text-right">{q ? num(q.p5, 2) : '—'}</TableCell>
										<TableCell class="text-right">{q ? num(q.p50, 2) : '—'}</TableCell>
										<TableCell class="text-right">{q ? num(q.p95, 2) : '—'}</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>

					<div class="mt-3 overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Sector</TableHead>
									<TableHead class="text-right">Median index</TableHead>
									<TableHead class="text-right">Change vs now</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each Object.keys(sectors).sort() as name (name)}
									{@const q = row?.sectors?.[name]}
									{@const chg = sectorReturn(name, h)}
									<TableRow>
										<TableCell>{name}</TableCell>
										<TableCell class="text-right">{q ? num(q.p50, 2) : '—'}</TableCell>
										<TableCell
											class={`text-right ${chg == null ? '' : chg < 0 ? 'text-loss' : 'text-gain'}`}
										>
											{chg == null ? '—' : pct(chg, 1)}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{/each}

				<p class="mt-4 text-xs text-muted-foreground">
					Percentiles are over Monte Carlo paths from one calibrated starting state — model output,
					not a forecast of released data.
				</p>
			</SectionCard>
		{/if}

		<!-- ============================================= transmission -->
		<SectionCard
			title="Shock transmission"
			description="How a change propagates. A sector or commodity move travels the input-output supply chain; a rate or spread move travels the discount-rate channel, scaled by each sector's duration. Different mechanisms, reported separately."
		>
			<div class="grid gap-2 sm:grid-cols-[1fr_auto_auto] sm:items-end">
				<div class="grid gap-2">
					<Label for="tx-source">Source</Label>
					<Select type="single" items={TRANSMISSION_SOURCE_ITEMS} bind:value={txSource} />
				</div>
				<div class="grid gap-2">
					<Label for="tx-delta">Move (%)</Label>
					<Input id="tx-delta" type="number" bind:value={txDelta} class="w-28" />
				</div>
				<Button onclick={runTransmission}>Trace</Button>
			</div>

			{#if transmission}
				<p class="mt-3 text-sm text-muted-foreground">{transmission.note}</p>
				<div class="mt-3 overflow-x-auto">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Sector</TableHead>
								<TableHead>Channel</TableHead>
								<TableHead class="text-right">Impact</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each transmission.impacts.slice(0, 12) as i (i.sector + (i.order ?? ''))}
								<TableRow>
									<TableCell>{i.sector}</TableCell>
									<TableCell class="text-muted-foreground">
										{i.channel}{i.order ? ` · order ${i.order}` : ''}
									</TableCell>
									<TableCell class={`text-right ${i.impact_pct < 0 ? 'text-loss' : 'text-gain'}`}>
										{pct(i.impact_pct, 2)}
									</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</div>
			{/if}
		</SectionCard>

		<!-- ======================================== regime + fork history -->
		<div class="grid gap-6 lg:grid-cols-2">
			<SectionCard title="Regime probabilities" description="How firmly the model holds its classification. A near-tie is a transition, not a state.">
				<div class="overflow-x-auto">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Regime</TableHead>
								<TableHead class="text-right">Probability</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each regimeProbs as [name, p] (name)}
								<TableRow>
									<TableCell>
										{#if name === regime}
											<StatusBadge tone="info">{name} · current</StatusBadge>
										{:else}
											<span class="text-muted-foreground">{name}</span>
										{/if}
									</TableCell>
									<TableCell class="text-right">{num(p * 100, 1)}%</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</div>
			</SectionCard>

			<SectionCard
				title="Fork history"
				description="Every scenario is recorded with its shocks, seed and result, so a cited run can be reproduced exactly."
			>
				{#if !forks.length}
					<EmptyState
						title="No scenarios run yet"
						description="Pick a quick scenario above, or build your own shocks, then run it."
					/>
				{:else}
					<div class="overflow-x-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Label</TableHead>
									<TableHead class="text-right">Seed</TableHead>
									<TableHead class="text-right">Paths</TableHead>
									<TableHead class="text-right">Days</TableHead>
									<TableHead class="text-right">Shocks</TableHead>
									<TableHead />
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each forks as f (f.fork_id)}
									<TableRow>
										<TableCell>
											{f.label || '—'}
											<div class="font-mono text-xs text-muted-foreground">{f.fork_id}</div>
										</TableCell>
										<TableCell class="text-right">{f.seed}</TableCell>
										<TableCell class="text-right">{f.n_paths}</TableCell>
										<TableCell class="text-right">{f.horizon_days}</TableCell>
										<TableCell class="text-right">{(f.shocks || []).length}</TableCell>
										<TableCell class="text-right">
											<Button variant="outline" size="sm" onclick={() => loadFork(f.fork_id)}>
												Load
											</Button>
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{/if}
			</SectionCard>
		</div>

		{#if scenarios.length}
			<SectionCard title="Scenario library" description="Saved scenario definitions, reusable across runs.">
				<div class="overflow-x-auto">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Name</TableHead>
								<TableHead>Kind</TableHead>
								<TableHead class="text-right">Shocks</TableHead>
								<TableHead class="text-right">Runs</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each scenarios as s (s.id)}
								<TableRow>
									<TableCell>{s.name}</TableCell>
									<TableCell class="text-muted-foreground">{s.kind}</TableCell>
									<TableCell class="text-right">{(s.shocks || []).length}</TableCell>
									<TableCell class="text-right">{s.runs}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</div>
			</SectionCard>
		{/if}
	</AsyncState>
</div>
