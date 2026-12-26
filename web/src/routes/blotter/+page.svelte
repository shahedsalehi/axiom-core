<script>
	/**
	 * Live Trade Blotter — every Alpaca order/fill and PaperBook fill in one log.
	 *
	 * Migrated onto the design system: StatCards for the order counters, shadcn
	 * Table for both the order log and plan-vs-execution, StatusBadge for status
	 * and side (semantic tones instead of tint-red/tint-amber/tint-blue), and
	 * AsyncState for the loading/empty branches. Slippage keeps its sign meaning:
	 * positive slippage is a cost, so it reads as a loss.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { fmtMoney, fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';

	// ---- state (runes) ----
	let blotter = $state(null);
	let planVsExec = $state(null);
	let loading = $state(true);
	let pveLoading = $state(true);
	let error = $state('');
	let paper = $state('all');
	let autoRefresh = $state(true);
	let lastUpdated = $state(null);
	let orderRequest = 0;
	let comparisonRequest = 0;
	// Sorting is presentation only: it reorders the orders the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');

	const SORT_FIELDS = {
		symbol: 'symbol',
		side: 'side',
		ordered: 'qty',
		filled: 'filled_qty',
		type: 'type',
		limit: 'limit_price',
		avg_fill: 'avg_fill_price',
		commission: 'commission',
		status: 'status',
		created: 'created',
		source: 'source'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const orders = $derived(
		sortField && blotter?.orders
			? sortRows(blotter.orders, byPath(sortField), { direction: sortDirection })
			: blotter?.orders ?? []
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	async function loadOrders() {
		const requestId = ++orderRequest;
		error = '';
		loading = true;
		try {
			const p = paper === 'all' ? null : paper === 'true';
			const result = await api.blotter.list(200, p);
			if (requestId !== orderRequest) return;
			blotter = result;
			lastUpdated = new Date();
		} catch (e) {
			if (requestId !== orderRequest) return;
			error = e.message || 'Failed to load the blotter.';
			blotter = null;
		} finally {
			if (requestId === orderRequest) loading = false;
		}
	}

	async function loadPlanVsExec() {
		const requestId = ++comparisonRequest;
		pveLoading = true;
		try {
			const p = paper === 'all' ? null : paper === 'true';
			const result = await api.blotter.planVsExecution(p);
			if (requestId === comparisonRequest) planVsExec = result;
		} catch (e) {
			if (requestId === comparisonRequest) {
				planVsExec = { rows: [], summary: {}, note: e.message || 'Plan-vs-execution unavailable.' };
			}
		} finally {
			if (requestId === comparisonRequest) pveLoading = false;
		}
	}

	function refresh() {
		loadOrders();
		loadPlanVsExec();
	}

	function changeAccount(event) {
		paper = event.currentTarget.value;
		refresh();
	}

	onMount(() => {
		refresh();
		const t = setInterval(() => {
			if (autoRefresh) refresh();
		}, 15000);
		return () => clearInterval(t);
	});

	/** Order status → semantic tone. Anything unrecognised is informational. */
	function statusTone(status) {
		const s = String(status || '');
		if (s === 'filled') return 'gain';
		if (['cancelled', 'canceled', 'expired', 'rejected', 'failed', 'stopped', 'suspended'].includes(s)) return 'loss';
		if (s === 'partially_filled') return 'warn';
		if (s) return 'info';
		return 'muted';
	}

	/** Side → tone. Long is a position taken, short is the opposite. */
	function sideTone(side) {
		return String(side || '') === 'sell' ? 'loss' : 'gain';
	}

	/** Plan-vs-execution result → tone. */
	function fillTone(status) {
		if (status === 'filled') return 'gain';
		if (status === 'partial') return 'warn';
		return 'loss';
	}

	function fmtWhen(v) {
		if (!v) return '—';
		const t = typeof v === 'number' ? new Date(v * 1000) : new Date(v);
		if (isNaN(t.getTime())) return String(v).slice(0, 19).replace('T', ' ');
		return t.toLocaleString('en-US', { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
	}

	/** Slippage → tone. Paying more than planned is a loss; better is a gain. */
	function slipTone(v) {
		if (v === null || v === undefined || isNaN(v)) return 'neutral';
		return v > 0 ? 'loss' : 'gain';
	}

	function slipClass(v) {
		if (v === null || v === undefined || isNaN(v)) return 'text-muted-foreground';
		return v > 0 ? 'text-loss' : 'text-gain';
	}

	const pveNote = $derived(planVsExec?.note || '');
	const pveAuthIssue = $derived(
		!!pveNote && (pveNote.toLowerCase().includes('401') || pveNote.toLowerCase().includes('unauthor'))
	);
</script>

<PageHeader
	title="Live Trade Blotter"
	description="Every Alpaca order/fill and PaperBook fill in one log — create → route → fill → allocate → cancel, with fill price, partial fills and working orders. Compare intent vs execution to spot slippage."
>
	{#snippet actions()}
		<div class="flex flex-wrap items-center gap-2.5">
			<Label for="bl-account" class="text-xs text-muted-foreground">Account</Label>
			<select
				id="bl-account"
				bind:value={paper}
				onchange={changeAccount}
				class="h-7 w-[120px] rounded-lg border border-input bg-transparent px-2 text-xs"
			>
				<option value="all">All</option>
				<option value="true">Paper</option>
				<option value="false">Live</option>
			</select>
			<Button onclick={refresh} disabled={loading}>{loading ? 'Refreshing…' : '↻ Refresh'}</Button>
			<label class="flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground">
				<input type="checkbox" bind:checked={autoRefresh} class="accent-primary" />
				auto-refresh 15s
			</label>
			{#if lastUpdated}
				<span class="tnum text-[11px] text-muted-foreground">updated {lastUpdated.toLocaleTimeString()}</span>
			{/if}
		</div>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</p>
	{/if}

	<AsyncState loading={loading} error={''} emptyWhen={!loading && !(blotter?.count > 0)} rows={3} retry={loadOrders}>
		{#snippet empty()}
			<SectionCard title="Order log">
				{#if error}
					<p class="mb-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
						{error}
					</p>
				{/if}
				<EmptyState
					title={blotter?.note || 'No orders yet'}
					description="Connect Alpaca keys (Settings → Alpaca) or track a paper strategy to populate the blotter."
				/>
			</SectionCard>
		{/snippet}

		<div class="space-y-6">
			<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
				<StatCard
					label="Orders"
					value={blotter.count}
					sub={blotter.sources.length ? blotter.sources.join(' · ') : 'no sources'}
				/>
				<StatCard label="Working" value={blotter.working_count} sub="open / in flight" />
				<StatCard label="Filled" value={blotter.filled_count} tone="gain" sub="executed orders" />
				<StatCard
					label="Partial fills"
					value={blotter.partial_count}
					tone={blotter.partial_count > 0 ? 'warn' : 'neutral'}
					sub="filled < ordered"
				/>
			</div>

			<SectionCard title="Order log ({blotter.count})" description="working orders first" flush overflow="visible">
				<Table sticky>
					<TableHeader>
						<TableRow>
							<SortHeader column="symbol" label="Symbol" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="side" label="Side" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="ordered" label="Ordered" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="filled" label="Filled" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="type" label="Type" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="limit" label="Limit" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="avg_fill" label="Avg fill" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="commission" label="Commission" align="right" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="status" label="Status" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="created" label="Created" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="source" label="Source" {sortKey} {sortDirection} onsort={onSort} />
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each orders as o}
							<TableRow class={cn(o.partial && 'bg-warn/5')}>
								<TableCell class="font-mono font-semibold">{o.symbol}</TableCell>
								<TableCell>
									<StatusBadge tone={sideTone(o.side)}>{o.side}</StatusBadge>
								</TableCell>
								<TableCell class="tnum text-right">{fmtNum(o.qty)}</TableCell>
								<TableCell class="tnum text-right">
									{o.filled_qty ? fmtNum(o.filled_qty) : '—'}
								</TableCell>
								<TableCell>{o.type}{o.order_class === 'bracket' ? ' (bracket)' : ''}</TableCell>
								<TableCell class="tnum text-right">{o.limit_price != null ? fmtNum(o.limit_price, 2) : '—'}</TableCell>
								<TableCell class="tnum text-right">{o.avg_fill_price != null ? fmtNum(o.avg_fill_price, 2) : '—'}</TableCell>
								<TableCell class="tnum text-right">{o.commission != null ? fmtMoney(o.commission, 2) : '—'}</TableCell>
								<TableCell>
									<div class="flex items-center gap-1.5">
										<StatusBadge tone={statusTone(o.status)}>{o.status}</StatusBadge>
										{#if o.partial}
											<StatusBadge tone="warn">partial</StatusBadge>
										{/if}
									</div>
								</TableCell>
								<TableCell class="tnum text-[11px]">{fmtWhen(o.created)}</TableCell>
								<TableCell>
									<span class="text-[10px] text-muted-foreground"
										>{o.source}{o.account ? ` · ${o.account}` : ''}</span
									>
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</SectionCard>
		</div>
	</AsyncState>

	<SectionCard title="Plan vs execution — slippage per idea">
		{#snippet actions()}
			<Button variant="secondary" size="sm" onclick={loadPlanVsExec} disabled={pveLoading}>
				{pveLoading ? 'Comparing…' : '↻ reload'}
			</Button>
		{/snippet}

		{#if pveLoading}
			<p class="text-xs text-muted-foreground">Comparing…</p>
		{:else if planVsExec?.rows?.length}
			{#if pveNote}
				<div class="mb-3 rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
					{#if pveAuthIssue}
						⚠️ Fills unavailable — Alpaca authorization issue.
						<span class="mt-1 block text-xs opacity-90">{pveNote}</span>
					{:else}
						{pveNote}
					{/if}
				</div>
			{/if}

			<div class="mb-3 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
					<StatCard label="Ideas" value={planVsExec.summary.ideas} sub="intended orders" />
					<StatCard
						label="Filled"
						value={planVsExec.summary.filled}
						tone="gain"
						sub="{planVsExec.summary.partial} partial · {planVsExec.summary.no_fill} no fill"
					/>
					<StatCard
						label="Avg slippage"
						value={planVsExec.summary.avg_slippage_bps == null ? '—' : `${fmtNum(planVsExec.summary.avg_slippage_bps, 1)} bps`}
						tone={slipTone(planVsExec.summary.avg_slippage_bps)}
						sub="vs planned entry"
					/>
					<StatCard
						label="No confirmed fill"
						value={planVsExec.summary.no_fill}
						tone={planVsExec.summary.no_fill > 0 ? 'warn' : 'neutral'}
						sub="from the selected broker feed"
					/>
			</div>
			{#if planVsExec.summary.estimated}
				<p class="mb-3 text-xs text-muted-foreground">Historical estimates appear in the table. The totals use ledger-linked fills.</p>
			{/if}

			<Table>
				<TableHeader>
					<TableRow>
						<TableHead>Symbol</TableHead>
						<TableHead>Side</TableHead>
						<TableHead class="text-right">Plan entry</TableHead>
						<TableHead class="text-right">Fill price</TableHead>
						<TableHead class="text-right">Slippage $</TableHead>
						<TableHead class="text-right">Slippage bps</TableHead>
						<TableHead class="text-right">Filled %</TableHead>
						<TableHead>Result</TableHead>
						<TableHead>Plan</TableHead>
					</TableRow>
				</TableHeader>
				<TableBody>
					{#each planVsExec.rows as r}
						<TableRow class={cn(r.status === 'partial' && 'bg-warn/5', r.status === 'no_fill' && 'opacity-65')}>
							<TableCell class="font-mono font-semibold">{r.symbol}</TableCell>
							<TableCell>
								<StatusBadge tone={sideTone(r.side)}>{r.side}</StatusBadge>
							</TableCell>
							<TableCell class="tnum text-right">{r.idea_entry != null ? fmtNum(r.idea_entry, 2) : '—'}</TableCell>
							<TableCell class="tnum text-right">{r.fill_price != null ? fmtNum(r.fill_price, 2) : '—'}</TableCell>
							<TableCell class={cn('tnum text-right', slipClass(r.slippage))}>
								{r.slippage != null ? (r.slippage > 0 ? '+' : '') + fmtNum(r.slippage, 2) : '—'}
							</TableCell>
							<TableCell class={cn('tnum text-right', slipClass(r.slippage_bps))}>
								{r.slippage_bps != null ? (r.slippage_bps > 0 ? '+' : '') + fmtNum(r.slippage_bps, 1) + ' bps' : '—'}
							</TableCell>
							<TableCell class="tnum text-right">{r.filled_pct != null ? fmtNum(r.filled_pct * 100, 0) + '%' : '—'}</TableCell>
							<TableCell>
								<StatusBadge tone={r.attribution === 'estimated' ? 'muted' : fillTone(r.status)}>
									{r.attribution === 'estimated' ? 'Estimated' : r.status === 'no_fill' ? 'Unconfirmed' : r.status}
								</StatusBadge>
								{#if r.account}<span class="ml-1 text-xs text-muted-foreground">{r.account}</span>{/if}
							</TableCell>
							<TableCell
								class="max-w-[220px] truncate text-[11px]"
								title={r.plan_title}
							>
								{r.plan_date || '—'}
								{#if r.plan_id}
									· <a class="text-primary underline" href={`/plans/${encodeURIComponent(r.plan_id)}`}>{r.idea_id || r.plan_id}</a>
								{/if}
							</TableCell>
						</TableRow>
					{/each}
				</TableBody>
			</Table>
		{:else}
			<EmptyState title="No plan-vs-execution data yet" description={pveNote} />
		{/if}
	</SectionCard>
</div>
