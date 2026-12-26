<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import { fmtNum, fmtPct } from '$lib/format';
	import { baseOption, chartTokens } from '$lib/chart-theme.js';
	import { toast } from 'svelte-sonner';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Badge } from '$lib/components/ui/badge/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import {
		AlertDialog,
		AlertDialogAction,
		AlertDialogCancel,
		AlertDialogContent,
		AlertDialogDescription,
		AlertDialogFooter,
		AlertDialogHeader,
		AlertDialogTitle
	} from '$lib/components/ui/alert-dialog/index.js';

	let strategies = $state([]);
	let loaded = $state(false);
	let running = $state(false);
	let error = $state('');
	let info = $state('');

	let selected = $state(new Set());
	let compareR = $state(null);
	let compareLoading = $state(false);
	let detail = $state(null);
	let names = $state({});

	let presets = $state([]);
	let presetsLoaded = $state(false);
	let presetSymbols = $state({});
	let importing = $state(null);

	// applyTheme() toggles the `dark` class on <html>; bump a tick so the chart
	// options are rebuilt and re-read the chart tokens.
	let themeTick = $state(0);

	onMount(() => {
		const mo = new MutationObserver(() => themeTick++);
		mo.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-base'] });
		return () => mo.disconnect();
	});

	onMount(async () => {
		await load();
		try {
			const r = await api.library.presets();
			presets = r.presets || [];
			for (const p of presets) presetSymbols[p.id] = p.suggested_symbols?.[0] || 'SPY';
			presetsLoaded = true;
		} catch (e) {
			error = e.message;
		}
		loadPlugins();
	});

	// Action feedback goes to sonner; the initial library load failure is the one
	// case AsyncState renders inline (see `loadError`).
	$effect(() => {
		if (error) toast.error(error);
	});
	$effect(() => {
		if (info) toast.success(info);
	});

	async function load() {
		error = '';
		try {
			const r = await api.library.list();
			strategies = r.strategies || [];
			for (const s of strategies) names[s.id] = s.name;
			selected = new Set(strategies.slice(0, 3).map((s) => s.id));
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	}

	async function importPreset(p, withSnapshot = false) {
		error = '';
		info = '';
		importing = p.id;
		try {
			const r = await api.library.importPreset({
				preset_id: p.id,
				symbol: presetSymbols[p.id] || '',
				with_snapshot: withSnapshot
			});
			info = `Imported "${r.name}" into the library from preset "${p.name}".`;
			await load();
			selected.add(r.id);
			selected = new Set(selected);
			compareR = null;
		} catch (e) {
			error = e.message;
		} finally {
			importing = null;
		}
	}

	function profileLabel(p) {
		return p.profile || (p.kind === 'portfolio' ? 'balanced' : '');
	}

	// A profile is a risk posture, so it is a tone: aggressive is a loss profile,
	// conservative a gain one, balanced needs judgement.
	function profileTone(p) {
		const profile = p.profile || 'balanced';
		if (profile === 'aggressive') return 'loss';
		if (profile === 'conservative') return 'gain';
		return 'warn';
	}

	// human-readable parameter list for preset cards (no raw JSON)
	function paramList(obj) {
		if (!obj || typeof obj !== 'object') return '—';
		const entries = Object.entries(obj);
		if (!entries.length) return '—';
		return entries
			.map(([k, v]) => {
				const label = k.replace(/[_-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
				let val = '—';
				if (v === null || v === undefined) val = '—';
				else if (typeof v === 'object') val = JSON.stringify(v);
				else val = String(v);
				return `${label}: ${val}`;
			})
			.join(' · ');
	}

	// strategy plugins (#47)
	let plugins = $state([]);
	let pluginSymbol = $state('SPY');
	let pluginName = $state('');
	let pluginLookback = $state(20);
	let creatingPlugin = $state(false);

	async function loadPlugins() {
		try {
			const r = await api.plugins.list();
			plugins = r.plugins || [];
		} catch (e) {
			error = e.message;
		}
	}

	async function createPlugin() {
		error = '';
		creatingPlugin = true;
		try {
			const r = await api.plugins.create({
				symbol: pluginSymbol.trim().toUpperCase(),
				name: pluginName.trim(),
				lookback: pluginLookback
			});
			info = `Created plugin "${r.created}". Reload the library to use "${r.strategies.at(-1)?.name}".`;
			pluginName = '';
			await loadPlugins();
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			creatingPlugin = false;
		}
	}

	function toggle(id) {
		if (selected.has(id)) selected.delete(id);
		else selected.add(id);
		selected = new Set(selected);
		compareR = null;
	}

	async function runCompare() {
		if (!selected.size) return;
		compareLoading = true;
		error = '';
		try {
			compareR = await api.library.compare([...selected]);
			if (compareR.entries.length === 1) {
				detail = await api.library.get(compareR.entries[0].id);
			}
		} catch (e) {
			error = e.message;
		} finally {
			compareLoading = false;
		}
	}

	async function recordSnapshot(s) {
		error = '';
		info = '';
		running = true;
		try {
			let res;
			if (s.kind === 'portfolio') {
				res = await api.portfolio({
					symbols: s.symbols,
					strategy: s.strategy,
					strategy_params: s.strategy_params || {},
					start: s.start || '2000-01-01',
					end: s.end || '2026-12-31',
					initial_capital: 100000,
					weights: s.weights || {},
					rebalance: s.rebalance || 'monthly',
					commission_pct: s.commission_pct,
					slippage_bps: s.slippage_bps,
					sizing_mode: 'fixed_fraction',
					sizing_params: { fraction: 0.97 },
					risk_params: {}
				});
				await api.library.record(s.id, { metrics: res.metrics, equity: res.equity_curve });
			} else {
				res = await api.backtest({
					symbol: s.symbol,
					strategy: s.strategy,
					strategy_params: s.strategy_params || {},
					start: s.start || '2000-01-01',
					end: s.end || '2026-12-31',
					initial_capital: 100000,
					commission_pct: s.commission_pct,
					slippage_bps: s.slippage_bps,
					sizing_mode: 'fixed_fraction',
					sizing_params: { fraction: 0.97 },
					risk_params: {}
				});
				await api.library.record(s.id, { metrics: res.metrics, equity: res.equity_curve });
			}
			info = `Recorded a new performance snapshot for "${s.name}" (${res.metrics.sharp ? 'ok' : ''}${res.metrics.total_return != null ? ' ret ' + Math.round(res.metrics.total_return * 100) + '%' : ''}).`;
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
		}
	}

	// Delete is confirmed through an AlertDialog before the same API call runs.
	let deleteOpen = $state(false);
	let pendingDelete = $state(null);

	function askDelete(s) {
		pendingDelete = { id: s.id, name: s.name };
		deleteOpen = true;
	}

	async function confirmDelete() {
		const id = pendingDelete?.id;
		deleteOpen = false;
		pendingDelete = null;
		if (id) await deleteStrategy(id);
	}

	async function deleteStrategy(id) {
		error = '';
		try {
			await api.library.del(id);
			if (detail?.id === id) detail = null;
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	function openDetail(id) {
		api.library.get(id).then((d) => (detail = d)).catch((e) => (error = e.message));
	}

	function timeAgo(ts) {
		if (!ts) return '—';
		const s = Math.floor(Date.now() / 1000 - ts);
		if (s < 60) return `${s}s ago`;
		if (s < 3600) return `${Math.floor(s / 60)}m ago`;
		if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
		return `${Math.floor(s / 86400)}d ago`;
	}

	function latestMetrics(s) {
		return s.latest?.metrics || {};
	}

	function compareCurveDates() {
		if (!compareR?.curves.length) return [];
		return compareR.curves[0].points.map((p) => p.date);
	}

	let compareOption = $derived.by(() => {
		if (!compareR) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { type: 'scroll', textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 32, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: compareCurveDates(),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis, scale: true },
			series: compareR.curves.map((c, i) => ({
				name: c.name,
				type: 'line',
				// normalize each curve to start at 100 for an apples-to-apples comparison
				data: c.points.map((p) => ((p.equity / (c.points[0]?.equity || 1)) * 100).toFixed(2)),
				showSymbol: false,
				lineStyle: { width: 1.8, color: t.series[i % t.series.length] },
				itemStyle: { color: t.series[i % t.series.length] }
			}))
		};
	});

	let trackOption = $derived.by(() => {
		if (!detail) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			grid: { left: 8, right: 8, top: 16, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: detail.history.map((h) => h.date),
				axisLabel: { color: t.axis, rotate: 45, fontSize: 10 }
			},
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Sharpe',
					type: 'line',
					data: detail.history.map((h) => h.metrics.sharpe),
					showSymbol: true,
					symbolSize: 8,
					itemStyle: { color: t.primary },
					lineStyle: { color: t.primary, width: 2 }
				},
				{
					name: 'Total Return',
					type: 'bar',
					data: detail.history.map((h) => (h.metrics.total_return * 100).toFixed(2)),
					itemStyle: { color: t.gain },
					barMaxWidth: 24
				}
			]
		};
	});
</script>

<PageHeader
	title="Strategy Library"
	description="Named strategies saved from the Backtest Studio and Portfolio pages, each with its own historical performance track record. Select strategies to compare them side-by-side."
>
	{#snippet actions()}
		<Badge variant="outline">{strategies.length} saved strategies</Badge>
		<Button disabled={!selected.size || compareLoading} onclick={runCompare}>
			{compareLoading ? 'Comparing…' : `Compare selected (${selected.size})`}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<AsyncState
		loading={!presetsLoaded}
		error={!presetsLoaded ? error : ''}
		retry={load}
		emptyWhen={presetsLoaded && !presets.length}
	>
		{#snippet empty()}
			<EmptyState
				title="No presets available"
				description="The preset library returned nothing — reload the page to try again."
			/>
		{/snippet}
		<SectionCard title="Presets gallery — one-click import">
			{#snippet actions()}
				<Badge variant="secondary">{presets.length} presets</Badge>
			{/snippet}
			<div class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
					{#each presets as p (p.id)}
						<div class="flex flex-col gap-2.5 rounded-lg border bg-card p-4">
								<div class="flex items-start justify-between gap-2">
									<div class="min-w-0">
										<h3 class="truncate text-sm font-semibold">{p.name}</h3>
										<div class="mt-0.5 text-[11px] text-muted-foreground">
											{p.kind === 'portfolio'
												? p.symbols.join(', ')
												: p.strategy + ' on ' + p.suggested_symbols.join(', ')}
										</div>
									</div>
									<StatusBadge tone={profileTone(p)}>
										{profileLabel(p) || 'balanced'}
									</StatusBadge>
								</div>
								<p class="flex-1 text-xs text-muted-foreground">{p.description}</p>
								<p class="text-xs leading-relaxed text-muted-foreground" title="Strategy parameters">
									Params: {paramList(p.strategy_params)}
								</p>
								<div class="mt-auto flex flex-wrap items-end gap-2 border-t pt-3">
									{#if p.kind === 'single'}
										<div class="grid min-w-[96px] max-w-[130px] flex-1 gap-1.5">
											<Label
												for={`preset-symbol-${p.id}`}
												class="text-[11px] uppercase tracking-wide text-muted-foreground"
											>
												Symbol
											</Label>
											<Input
												id={`preset-symbol-${p.id}`}
												bind:value={presetSymbols[p.id]}
												class="h-7"
											/>
										</div>
									{/if}
									<div class="flex flex-wrap gap-2">
										<Button
											size="sm"
											disabled={importing !== null}
											onclick={() => importPreset(p, false)}
											aria-busy={importing === p.id}
										>
											{importing === p.id ? 'Importing…' : 'Import'}
										</Button>
										<Button
											size="sm"
											variant="ghost"
											disabled={importing !== null || p.kind === 'portfolio'}
											onclick={() => importPreset(p, true)}
										>
											Import + backtest
										</Button>
									</div>
								</div>
							</div>
						{/each}
					</div>
		</SectionCard>
	</AsyncState>

	<SectionCard title="Strategy plugins" description="drop-in files auto-registered — no core edits">
		{#snippet actions()}
			<Badge variant="secondary">{plugins.length} plugins</Badge>
		{/snippet}
		<p class="mb-3 text-xs text-muted-foreground">
			The LLM (or you) drops a strategy file into <code>backend/strategies_plugins/</code> and it becomes
			usable in Backtest/Analytics/research instantly. Generate one from the template below:
		</p>
		<div class="flex flex-wrap items-end gap-3">
			<div class="grid w-[100px] gap-1.5">
				<Label for="plugin-symbol">Symbol</Label>
				<Input id="plugin-symbol" type="text" bind:value={pluginSymbol} />
			</div>
			<div class="grid w-[200px] gap-1.5">
				<Label for="plugin-name">Name (optional)</Label>
				<Input id="plugin-name" type="text" bind:value={pluginName} placeholder="spy_momentum" />
			</div>
			<div class="grid w-[90px] gap-1.5">
				<Label for="plugin-lookback">Lookback</Label>
				<Input id="plugin-lookback" type="number" bind:value={pluginLookback} min="2" />
			</div>
			<Button size="sm" onclick={createPlugin} disabled={creatingPlugin}>Generate plugin</Button>
		</div>
		{#if plugins.length}
			<div class="mt-3 flex flex-wrap gap-1.5">
				{#each plugins as p (p)}
					<Badge variant="outline">{p}</Badge>
				{/each}
			</div>
		{:else}
			<EmptyState
				title="No plugins installed yet"
				description="Drop a Strategy subclass into backend/strategies_plugins/ and it auto-registers as a usable strategy."
			/>
		{/if}
	</SectionCard>

	<AsyncState
		loading={!loaded}
		error={!loaded ? error : ''}
		retry={load}
		emptyWhen={loaded && !strategies.length}
	>
		{#snippet empty()}
			<EmptyState
				title="No saved strategies yet"
				description="Run a backtest on the Backtest page and click “Save as strategy”."
			/>
		{/snippet}
		{#if compareR && compareR.curves.length > 1}
			<SectionCard
				title="Normalized equity comparison ({compareR.as_of.filter(Boolean).join(' · ')})"
			>
				<Chart option={compareOption} key={themeTick} height="300px" />
			</SectionCard>
		{/if}

		{#if compareR}
			<SectionCard title="Latest metrics comparison" flush>
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Strategy</TableHead>
							<TableHead class="text-right">Return</TableHead>
							<TableHead class="text-right">CAGR</TableHead>
							<TableHead class="text-right">Sharpe</TableHead>
							<TableHead class="text-right">Sortino</TableHead>
							<TableHead class="text-right">Max DD</TableHead>
							<TableHead class="text-right">Win %</TableHead>
							<TableHead class="text-right">Trades</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each compareR.table as r (r.id)}
							<TableRow>
								<TableCell class="font-medium">{r.name}</TableCell>
								<TableCell
									class="tnum text-right {r.total_return >= 0 ? 'text-gain' : 'text-loss'}"
								>
									{fmtPct(r.total_return)}
								</TableCell>
								<TableCell class="tnum text-right">{fmtPct(r.cagr)}</TableCell>
								<TableCell class="tnum text-right">{fmtNum(r.sharpe, 2)}</TableCell>
								<TableCell class="tnum text-right">{fmtNum(r.sortino, 2)}</TableCell>
								<TableCell class="tnum text-right text-loss">{fmtPct(r.max_drawdown)}</TableCell>
								<TableCell class="tnum text-right">{fmtPct(r.win_rate)}</TableCell>
								<TableCell class="tnum text-right">{r.num_trades}</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</SectionCard>
		{/if}

		{#if detail}
			<SectionCard title="{detail.name} — track record (Sharpe over snapshots)">
				{#if detail.history?.length > 1}
					<Chart option={trackOption} key={themeTick} height="220px" />
				{:else}
					<p class="text-sm text-muted-foreground">
						Only 1 snapshot recorded. Run the strategy again and click “Record snapshot” to build a
						track record.
					</p>
				{/if}
				<div class="mt-3 flex flex-wrap gap-1.5">
					{#each detail.history as h (h.ts)}
						<StatusBadge tone="muted">
							{h.date}: {fmtNum(h.metrics.sharpe, 2)} sharpe · {fmtPct(h.metrics.total_return)}
						</StatusBadge>
					{/each}
				</div>
			</SectionCard>
		{/if}

		{#if strategies.length}
			<div class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
				{#each strategies as s (s.id)}
					{@const m = latestMetrics(s)}
					<div class="flex flex-col gap-2.5 rounded-lg border bg-card p-4">
						<div class="flex items-start justify-between gap-2">
							<div class="min-w-0">
								<h3 class="truncate text-sm font-semibold">{s.name}</h3>
								<div class="mt-0.5 text-xs text-muted-foreground">
									{s.kind} · {s.strategy}
									{#if s.kind === 'portfolio'}
										· {s.symbols.join(', ')}
									{:else}
										· {s.symbol}
									{/if}
								</div>
							</div>
							<Button
								size="sm"
								variant="ghost"
								onclick={() => toggle(s.id)}
								aria-pressed={selected.has(s.id)}
							>
								{selected.has(s.id) ? '✓ Selected' : 'Select'}
							</Button>
						</div>

						<div class="flex flex-wrap gap-x-5 gap-y-2">
							<div>
								<div class="text-[11px] text-muted-foreground">Return</div>
								<div
									class="tnum text-sm {m.total_return >= 0 ? 'text-gain' : 'text-loss'}"
								>
									{fmtPct(m.total_return)}
								</div>
							</div>
							<div>
								<div class="text-[11px] text-muted-foreground">Sharpe</div>
								<div class="tnum text-sm">{fmtNum(m.sharpe, 2)}</div>
							</div>
							<div>
								<div class="text-[11px] text-muted-foreground">Max DD</div>
								<div class="tnum text-sm text-loss">{fmtPct(m.max_drawdown)}</div>
							</div>
						</div>

						<div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground">
							<span>Snapshots <span class="tnum text-foreground">{s.snapshots}</span></span>
							<span>Updated <span class="text-foreground">{timeAgo(s.latest?.ts)}</span></span>
						</div>

						<div class="mt-auto flex flex-wrap items-center gap-2 border-t pt-3">
							<Button size="sm" onclick={() => recordSnapshot(s)} disabled={running}>
								Record snapshot (re-run)
							</Button>
							<Button size="sm" variant="ghost" onclick={() => openDetail(s.id)}>
								Track record
							</Button>
							<Button
								size="sm"
								variant="destructive"
								class="ml-auto"
								onclick={() => askDelete(s)}
							>
								Delete
							</Button>
						</div>
					</div>
				{/each}
			</div>
		{/if}
	</AsyncState>
</div>

<AlertDialog bind:open={deleteOpen}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Delete this strategy?</AlertDialogTitle>
			<AlertDialogDescription>
				“{pendingDelete?.name}” and its recorded performance snapshots will be removed from the library.
				This cannot be undone.
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction onclick={confirmDelete}>Delete</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>

