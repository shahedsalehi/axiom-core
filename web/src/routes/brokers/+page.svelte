<script>
	/**
	 * Multi-Broker Dashboard — one normalized view across every connected broker.
	 * Same four api.brokers.* calls and the same 20s auto-refresh; the presentation
	 * moved to StatCards (broker health + totals + cash), SectionCard/Table for
	 * cash, positions and orders, and StatusBadge for status/side chips.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtMoney, fmtNum } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { cn } from '$lib/utils.js';

	let overview = $state(null);
	let positions = $state(null);
	let orders = $state(null);
	let cash = $state(null);
	let loading = $state(true);
	let error = $state('');
	let autoRefresh = $state(true);
	let lastUpdated = $state(null);
	// Sorting is presentation only: it reorders the orders the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');

	const SORT_FIELDS = {
		broker: 'broker',
		symbol: 'symbol',
		side: 'side',
		qty: 'qty',
		type: 'type',
		limit: 'limit_price',
		avg_fill: 'avg_fill_price',
		status: 'status',
		created: 'created'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	// Same array the table renders; empty until the first load resolves, so the
	// derivation never touches a null `orders`.
	const orderRows = $derived(orders?.orders ?? []);
	const sortedRows = $derived(
		sortField ? sortRows(orderRows, byPath(sortField), { direction: sortDirection }) : orderRows
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	async function loadAll() {
		error = '';
		loading = true;
		try {
			const [ov, pos, ords, ca] = await Promise.all([
				api.brokers.overview(),
				api.brokers.positions(),
				api.brokers.orders(100),
				api.brokers.cash()
			]);
			overview = ov;
			positions = pos;
			orders = ords;
			cash = ca;
			lastUpdated = new Date();
		} catch (e) {
			error = e.message || 'Failed to load the broker dashboard.';
			overview = positions = orders = cash = null;
		} finally {
			loading = false;
		}
	}

	onMount(() => {
		loadAll();
		const t = setInterval(() => {
			if (autoRefresh) loadAll();
		}, 20000);
		return () => clearInterval(t);
	});

	/** Broker health → StatusBadge tone. */
	function statusTone(status) {
		return status === 'ok' ? 'gain' : 'loss';
	}

	/** Order side → StatusBadge tone (long is not "good", it is just the side). */
	function sideTone(side) {
		return String(side || '') === 'sell' ? 'loss' : 'gain';
	}

	/** Order status → StatusBadge tone, using the documented vocabulary. */
	function orderStatusTone(status) {
		const s = String(status || '');
		if (s === 'filled') return 'gain';
		if (['cancelled', 'canceled', 'expired', 'rejected', 'failed', 'stopped', 'suspended'].includes(s)) return 'loss';
		if (s === 'partially_filled') return 'warn';
		if (s) return 'info';
		return 'muted';
	}

	function fmtWhen(v) {
		if (!v) return '—';
		const t = typeof v === 'number' ? new Date(v * 1000) : new Date(v);
		if (isNaN(t.getTime())) return String(v).slice(0, 19).replace('T', ' ');
		return t.toLocaleString('en-US', { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' });
	}
</script>

<svelte:head><title>Axiom — Brokers</title></svelte:head>

<PageHeader
	title="Multi-Broker Dashboard"
	description="One normalized view across every connected broker — positions, orders, cash and account status, each row tagged with its source broker."
>
	{#snippet actions()}
		<div class="flex flex-wrap items-center gap-3">
			{#if lastUpdated}
				<span class="text-[11px] text-muted-foreground" aria-live="polite">
					updated {lastUpdated.toLocaleTimeString()}
				</span>
			{/if}
			<div class="flex items-center gap-2">
				<Switch id="brokers-auto-refresh" bind:checked={autoRefresh} size="sm" />
				<Label for="brokers-auto-refresh" class="text-xs text-muted-foreground">auto-refresh 20s</Label>
			</div>
			<Button variant="secondary" size="sm" onclick={loadAll} disabled={loading}>↻ Refresh</Button>
		</div>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<AsyncState
		{loading}
		{error}
		isEmpty={!overview}
		rows={4}
		retry={loadAll}
		emptyTitle="No broker data available"
		emptyDescription="Connect Alpaca keys (Settings → Alpaca) or add sample CSVs under backend/data/broker_samples/."
	>
		{#snippet empty()}
			<SectionCard title="Brokers">
				<EmptyState
					title="No broker data available"
					description="Connect Alpaca keys (Settings → Alpaca) or add sample CSVs under backend/data/broker_samples/."
				/>
			</SectionCard>
		{/snippet}

		<div class="space-y-6">
			<!-- Broker status -->
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				{#each overview.brokers as b (b.name)}
					<StatCard
						label={b.name}
						value={b.status === 'ok' ? 'online' : 'offline'}
						sub={b.note || 'connected'}
						tone={b.status === 'ok' ? 'neutral' : 'loss'}
					/>
				{/each}
			</div>

			<div class="flex flex-wrap gap-2">
				{#each overview.brokers as b (b.name)}
					<StatusBadge tone={statusTone(b.status)}>{b.name}: {b.status}</StatusBadge>
				{/each}
			</div>

			<!-- Totals -->
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				<StatCard
					label="Cash"
					value={fmtMoney(overview.totals.cash, 2)}
					sub="across {cash?.brokers?.length ?? 0} brokers"
				/>
				<StatCard
					label="Market value"
					value={fmtMoney(overview.totals.market_value, 2)}
					sub="open positions"
				/>
				<StatCard label="Positions" value={overview.totals.positions} sub="longs + shorts" />
				<StatCard label="Orders" value={overview.totals.orders} sub="recent order log" />
			</div>

			<!-- Cash by broker -->
			{#if cash?.brokers?.length}
				<SectionCard title="Cash by broker" flush>
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Broker</TableHead>
								<TableHead class="text-right">Cash</TableHead>
								<TableHead>Currency</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each cash.brokers as b (b.name)}
								<TableRow>
									<TableCell><StatusBadge tone="muted">{b.name}</StatusBadge></TableCell>
									<TableCell class="tnum text-right font-semibold">{fmtMoney(b.cash, 2)}</TableCell>
									<TableCell>{b.currency}</TableCell>
								</TableRow>
							{/each}
							<TableRow class="border-t-2">
								<TableCell class="font-semibold">Total</TableCell>
								<TableCell class="tnum text-right font-bold">{fmtMoney(cash.total, 2)}</TableCell>
								<TableCell>USD</TableCell>
							</TableRow>
						</TableBody>
					</Table>
				</SectionCard>
			{/if}

			<!-- Positions -->
			<SectionCard title="Positions ({positions?.totals?.positions ?? 0})" flush>
				{#snippet actions()}
					<span class="tnum text-[11px] text-muted-foreground">
						MV {fmtMoney(positions?.totals?.market_value, 2)} · P/L {positions?.totals?.unrealized_pl != null
							? fmtMoney(positions.totals.unrealized_pl, 2)
							: '—'}
					</span>
				{/snippet}
				{#if positions?.positions?.length}
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Broker</TableHead>
								<TableHead>Symbol</TableHead>
								<TableHead class="text-right">Qty</TableHead>
								<TableHead class="text-right">Avg price</TableHead>
								<TableHead class="text-right">Market value</TableHead>
								<TableHead class="text-right">Unrealized P/L</TableHead>
								<TableHead>Currency</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each positions.positions as p (p.broker + p.symbol)}
								<TableRow>
									<TableCell><StatusBadge tone="muted">{p.broker}</StatusBadge></TableCell>
									<TableCell class="font-mono font-semibold">{p.symbol}</TableCell>
									<TableCell class="tnum text-right">{fmtNum(p.qty)}</TableCell>
									<TableCell class="tnum text-right">{p.avg_price != null ? fmtMoney(p.avg_price, 2) : '—'}</TableCell>
									<TableCell class="tnum text-right">{p.market_value != null ? fmtMoney(p.market_value, 2) : '—'}</TableCell>
									<TableCell
										class={cn(
											'tnum text-right',
											p.unrealized_pl == null
												? 'text-muted-foreground'
												: p.unrealized_pl >= 0
													? 'text-gain'
													: 'text-loss'
										)}
									>
										{p.unrealized_pl != null ? fmtMoney(p.unrealized_pl, 2) : '—'}
									</TableCell>
									<TableCell>{p.currency}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				{:else}
					<EmptyState title="No open positions" description="No open positions were reported across brokers." />
				{/if}
			</SectionCard>

			<!-- Orders -->
			<SectionCard title="Orders ({orders?.count ?? 0})" description="newest first" flush overflow="visible">
				{#if orders?.orders?.length}
					<Table sticky>
						<TableHeader>
							<TableRow>
								<SortHeader column="broker" label="Broker" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="symbol" label="Symbol" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="side" label="Side" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="qty" label="Qty" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="type" label="Type" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="limit" label="Limit" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="avg_fill" label="Avg fill" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="status" label="Status" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="created" label="Created" {sortKey} {sortDirection} onsort={onSort} />
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each sortedRows as o (o.broker + o.id)}
								<TableRow>
									<TableCell><StatusBadge tone="muted">{o.broker}</StatusBadge></TableCell>
									<TableCell class="font-mono font-semibold">{o.symbol}</TableCell>
									<TableCell>
										{#if o.side}
											<StatusBadge tone={sideTone(o.side)}>{o.side}</StatusBadge>
										{:else}
											<span class="text-muted-foreground">—</span>
										{/if}
									</TableCell>
									<TableCell class="tnum text-right">{fmtNum(o.qty)}</TableCell>
									<TableCell>{o.type || '—'}</TableCell>
									<TableCell class="tnum text-right">{o.limit_price != null ? fmtMoney(o.limit_price, 2) : '—'}</TableCell>
									<TableCell class="tnum text-right">{o.avg_fill_price != null ? fmtMoney(o.avg_fill_price, 2) : '—'}</TableCell>
									<TableCell><StatusBadge tone={orderStatusTone(o.status)}>{o.status}</StatusBadge></TableCell>
									<TableCell class="tnum text-xs">{fmtWhen(o.created)}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				{:else}
					<EmptyState title="No orders yet" description="No recent orders were reported across brokers." />
				{/if}
			</SectionCard>
		</div>
	</AsyncState>
</div>
