<script>
	import { onMount, tick } from 'svelte';
	import { page } from '$app/state';
	import { afterNavigate } from '$app/navigation';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { fmtNum, fmtPct } from '$lib/format';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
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

	let experiments = $state([]);
	let stats = $state(null);
	let loaded = $state(false);
	let error = $state('');
	let filter = $state('best');
	let metric = $state('sharpe');
	let symbol = $state('');
	let strategy = $state('');
	let source = $state('');
	let start = $state('');
	let end = $state('');
	let confirmOpen = $state(false);
	let focusedId = $state(null);
	// Sorting is presentation only: it reorders the rows the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');

	const METRICS = ['sharpe', 'total_return', 'cagr', 'sortino', 'calmar', 'profit_factor', 'max_drawdown', 'win_rate'];
	const SOURCES = [
		{ key: '', label: 'All runs' },
		{ key: 'agent', label: 'Agent (overnight)' },
		{ key: 'user', label: 'App / manual' }
	];

	const SORT_FIELDS = {
		when: 'ts',
		source: 'source',
		tool: 'tool',
		symbol: 'symbol',
		strategy: 'strategy',
		total_return: 'metrics.total_return',
		cagr: 'metrics.cagr',
		sharpe: 'metrics.sharpe',
		sortino: 'metrics.sortino',
		max_drawdown: 'metrics.max_drawdown',
		win_rate: 'metrics.win_rate',
		num_trades: 'metrics.num_trades',
		profit_factor: 'metrics.profit_factor'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const sortedExperiments = $derived(
		sortField ? sortRows(experiments, byPath(sortField), { direction: sortDirection }) : experiments
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	function today() {
		return new Date().toISOString().slice(0, 10);
	}

	function getFocusId() {
		try { return new URL(page.url).searchParams.get('focus'); } catch { try { return new URL(window.location.href).searchParams.get('focus'); } catch { return null; } }
	}

	function applyFocus() {
		const fid = getFocusId();
		if (!fid) return;
		tick().then(() => {
			const el = document.getElementById('exp-' + fid);
			if (el) {
				el.scrollIntoView({ behavior: 'smooth', block: 'center' });
				focusedId = fid;
				setTimeout(() => { if (focusedId === fid) focusedId = null; }, 2500);
			}
		});
	}

	async function clearAll() {
		if (!experiments.length) return;
		try {
			await api.experiments.clear(source);
			toast.success(`Deleted ${experiments.length} experiment(s).`);
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	async function load() {
		loaded = false;
		error = '';
		try {
			let r;
			if (filter === 'best') {
				r = await api.experiments.best(metric, source, start, end);
			} else {
				r = await api.experiments.list(symbol.trim(), strategy.trim(), source, start, end);
			}
			experiments = r.experiments || [];
			stats = r.stats || null;
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
			applyFocus();
		}
	}

	async function del(id) {
		try {
			await api.experiments.del(id);
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	function fmtM(exp, key) {
		const v = exp.metrics?.[key];
		if (v == null) return '—';
		if (['total_return', 'cagr', 'max_drawdown', 'win_rate'].includes(key)) return fmtPct(v);
		return fmtNum(v, 2);
	}

	/** Source is a vocabulary, not a preference: agent = automated, user = manual. */
	function sourceTone(src) {
		return src === 'agent' ? 'info' : src === 'user' ? 'gain' : 'muted';
	}

	function sourceLabel(src) {
		return src === 'agent' ? 'Agent' : src === 'user' ? 'Me' : src;
	}

	const clearLabel = $derived(source ? `Clear ${source}` : 'Clear all');

	// afterNavigate registers via onMount internally, so it must be called during
	// component initialisation — calling it from inside an onMount callback throws
	// lifecycle_outside_component. Keep it at the top level.
	afterNavigate(() => applyFocus());
	onMount(() => { load(); });
</script>

<PageHeader
	title="Experiment Store"
	description="Every backtest, sweep, walk-forward and options test — from the overnight agent and your own UI runs — recorded in one place. Filter by who ran it, then browse, rank and compare."
>
	{#snippet actions()}
		{#if experiments.length}
			<Button variant="outline" size="sm" onclick={() => (confirmOpen = true)}>{clearLabel}</Button>
		{/if}
	{/snippet}
</PageHeader>

{#if error && loaded}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}

<SectionCard title="Filters" class="mb-6">
	<div class="flex flex-wrap items-end gap-4">
		<div class="grid gap-1.5">
			<Label for="exp-view">View</Label>
			<select
				id="exp-view"
				class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
				bind:value={filter}
				onchange={load}
			>
				<option value="best">Best by metric</option>
				<option value="all">All / filter</option>
			</select>
		</div>

		{#if filter === 'best'}
			<div class="grid gap-1.5">
				<Label for="exp-metric">Rank by</Label>
				<select
					id="exp-metric"
					class="h-8 rounded-lg border border-input bg-transparent px-2.5 text-sm outline-none focus-visible:border-ring"
					bind:value={metric}
					onchange={load}
				>
					{#each METRICS as m (m)}
						<option value={m}>{m}</option>
					{/each}
				</select>
			</div>
		{:else}
			<div class="grid gap-1.5">
				<Label for="exp-symbol">Symbol</Label>
				<Input id="exp-symbol" class="w-32" type="text" bind:value={symbol} />
			</div>
			<div class="grid gap-1.5">
				<Label for="exp-strategy">Strategy</Label>
				<Input id="exp-strategy" class="w-40" type="text" bind:value={strategy} />
			</div>
			<Button size="sm" onclick={load}>Filter</Button>
		{/if}
	</div>

	<div class="mt-4 flex flex-wrap items-center gap-3">
		<div class="inline-flex rounded-lg border border-border p-0.5">
			{#each SOURCES as s (s.key)}
				<button
					type="button"
					class={cn(
						'rounded-md px-3 py-1 text-xs font-medium transition-colors',
						s.key === source ? 'bg-primary text-primary-foreground' : 'text-muted-foreground hover:bg-accent'
					)}
					aria-pressed={s.key === source}
					onclick={() => { source = s.key; load(); }}
				>
					{s.label}
				</button>
			{/each}
		</div>

		{#if stats}
			<StatusBadge tone="muted">{stats.n} experiments</StatusBadge>
			{#if stats.by_source}
				{#each Object.entries(stats.by_source) as [src, n] (src)}
					<StatusBadge tone={sourceTone(src)}>{sourceLabel(src)} × {n}</StatusBadge>
				{/each}
			{/if}
			{#if filter === 'best'}<StatusBadge tone="info">{metric}</StatusBadge>{/if}
		{/if}
	</div>

	<div class="mt-4 flex flex-wrap items-end gap-3">
		<div class="grid gap-1.5">
			<Label for="exp-from">From (recorded)</Label>
			<Input id="exp-from" class="w-40" type="date" bind:value={start} max={end || today()} onchange={load} />
		</div>
		<div class="grid gap-1.5">
			<Label for="exp-to">To (recorded)</Label>
			<Input id="exp-to" class="w-40" type="date" bind:value={end} min={start} max={today()} onchange={load} />
		</div>
		{#if start || end}
			<Button variant="outline" size="sm" onclick={() => { start = ''; end = ''; load(); }}>Clear dates</Button>
			<span class="text-xs text-muted-foreground">showing runs recorded {start || '…'} → {end || '…'}</span>
		{/if}
	</div>

	<p class="mt-4 text-xs text-muted-foreground">
		Agent = LLM analyst tool runs · App/manual = anything through the UI or API (including scripted tests).
		Agent runs always carry a session id.
	</p>
</SectionCard>

<AsyncState loading={!loaded} {error} retry={load}>
	{#if !experiments.length}
		<EmptyState
			title="No experiments match"
			description="Run a research session (or a backtest) and the results land here automatically. Adjust or clear your filters to see more."
		/>
	{:else}
		{#if stats?.by_tool}
			<div class="mb-4 flex flex-wrap gap-2">
				{#each Object.entries(stats.by_tool) as [tool, n] (tool)}
					<StatusBadge tone="muted">{tool} × {n}</StatusBadge>
				{/each}
			</div>
		{/if}

		<SectionCard title="Results" description="{experiments.length} rows" flush overflow="visible">
			<Table sticky>
				<TableHeader>
					<TableRow>
						<SortHeader column="when" label="When" {sortKey} {sortDirection} onsort={onSort} class="w-28" />
						<SortHeader column="source" label="Source" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="tool" label="Tool" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="symbol" label="Symbol" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="strategy" label="Strategy" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="total_return" label="Return" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="cagr" label="CAGR" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="sharpe" label="Sharpe" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="sortino" label="Sortino" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="max_drawdown" label="Max DD" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="win_rate" label="Win %" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="num_trades" label="Trades" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<SortHeader column="profit_factor" label="PF" align="right" {sortKey} {sortDirection} onsort={onSort} />
						<TableHead><span class="sr-only">Actions</span></TableHead>
					</TableRow>
				</TableHeader>
				<TableBody>
					{#each sortedExperiments as e (e.id)}
						<TableRow
							id={"exp-" + e.id}
							class={cn(focusedId === e.id && 'bg-primary/10 ring-2 ring-inset ring-primary/40')}
						>
							<TableCell class="tnum whitespace-nowrap">
								{new Date(e.ts * 1000).toLocaleDateString()}
							</TableCell>
							<TableCell>
								<StatusBadge tone={sourceTone(e.source)}>{sourceLabel(e.source)}</StatusBadge>
							</TableCell>
							<TableCell><StatusBadge tone="muted">{e.tool}</StatusBadge></TableCell>
							<TableCell class="font-medium">{e.symbol || '—'}</TableCell>
							<TableCell class="text-xs">{e.strategy || '—'}</TableCell>
							<TableCell
								class={cn('tnum text-right', (e.metrics?.total_return ?? 0) >= 0 ? 'text-gain' : 'text-loss')}
							>
								{fmtM(e, 'total_return')}
							</TableCell>
							<TableCell class="tnum text-right">{fmtM(e, 'cagr')}</TableCell>
							<TableCell class="tnum text-right">{fmtM(e, 'sharpe')}</TableCell>
							<TableCell class="tnum text-right">{fmtM(e, 'sortino')}</TableCell>
							<TableCell class="tnum text-right text-loss">{fmtM(e, 'max_drawdown')}</TableCell>
							<TableCell class="tnum text-right">{fmtM(e, 'win_rate')}</TableCell>
							<TableCell class="tnum text-right">{e.metrics.num_trades ?? '—'}</TableCell>
							<TableCell class="tnum text-right">{fmtM(e, 'profit_factor')}</TableCell>
							<TableCell class="text-right">
								<Button
									variant="ghost"
									size="icon-sm"
									aria-label="Delete experiment {e.id}"
									onclick={() => del(e.id)}
								>
									✕
								</Button>
							</TableCell>
						</TableRow>
					{/each}
				</TableBody>
			</Table>
		</SectionCard>
	{/if}
</AsyncState>

<AlertDialog bind:open={confirmOpen}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Delete experiments?</AlertDialogTitle>
			<AlertDialogDescription>
				Delete all {experiments.length} experiment(s){source ? ` from source "${source}"` : ''}? This cannot be undone.
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction variant="destructive" onclick={clearAll}>Delete</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>

