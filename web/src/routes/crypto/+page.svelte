<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';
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
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	let data = $state(null);
	let loading = $state(true);
	let error = $state('');
	let lastUpdated = $state('');

	let top = $state(20);
	let sort = $state('rank');
	// Sorting is presentation only: it reorders the coins the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');

	const TOP_ITEMS = [
		{ value: '20', label: '20' },
		{ value: '30', label: '30' },
		{ value: '50', label: '50' }
	];
	const SORT_ITEMS = [
		{ value: 'rank', label: 'rank' },
		{ value: '24h', label: '24h %' },
		{ value: '7d', label: '7d %' },
		{ value: 'volume', label: 'volume' }
	];

	async function load() {
		loading = true;
		error = '';
		try {
			const res = await api.crypto.summary(top);
			if (res && res.ok === false) {
				error = res.error || 'Crypto data unavailable';
				data = null;
			} else {
				data = res;
				lastUpdated = new Date().toLocaleTimeString();
			}
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	function pickTop(v) {
		top = parseInt(v, 10) || 20;
		load();
	}

	// Up/down is a MEANING here, so it is a tone, not a colour literal.
	function changeTone(v) {
		if (v == null || isNaN(v)) return '';
		return v >= 0 ? 'text-gain' : 'text-loss';
	}

	function fmtCryptoPct(v) {
		if (v == null || isNaN(v)) return '—';
		// The backend contract is a FRACTION in a field unfortunately named *_pct
		// (`summary._pct` returns last/base - 1). Guessing "small values are already
		// percent" turned a real +0.5% move into +50%; trust the contract.
		let pct = v * 100;
		// if still tiny (<0.01) it was likely already a raw percent; avoid double-scale for e.g. 0.5 => 50%
		// heuristic: raw 0.5% would become 50% — but such small gainers are rare; prefer fraction interpretation
		// keep as-is; display with sign
		const s = pct.toFixed(2);
		return (pct > 0 ? '+' : '') + s + '%';
	}

	function fmtPrice(v) {
		if (v == null || isNaN(v)) return '—';
		const av = Math.abs(v);
		if (av >= 1000) return fmtNum(v, 2);
		if (av >= 1) return fmtNum(v, 2);
		if (av >= 0.01) return fmtNum(v, 4);
		return fmtNum(v, 6);
	}

	function fmtVol(v) {
		if (v == null || isNaN(v)) return '—';
		if (v >= 1e12) return '$' + (v / 1e12).toFixed(2) + 'T';
		if (v >= 1e9) return '$' + (v / 1e9).toFixed(2) + 'B';
		if (v >= 1e6) return '$' + (v / 1e6).toFixed(2) + 'M';
		if (v >= 1e3) return '$' + (v / 1e3).toFixed(1) + 'K';
		return '$' + fmtNum(v, 0);
	}

	function sortedCoins() {
		if (!data || !data.coins) return [];
		const arr = [...data.coins];
		if (sort === 'rank') arr.sort((a, b) => (a.rank ?? 999) - (b.rank ?? 999));
		else if (sort === '24h') arr.sort((a, b) => (b.change_24h_pct ?? -999) - (a.change_24h_pct ?? -999));
		else if (sort === '7d') arr.sort((a, b) => (b.change_7d_pct ?? -999) - (a.change_7d_pct ?? -999));
		else if (sort === 'volume') arr.sort((a, b) => (b.volume_usd ?? 0) - (a.volume_usd ?? 0));
		return arr;
	}

	const SORT_FIELDS = {
		rank: 'rank',
		symbol_name: 'symbol',
		price: 'price',
		change_24h: 'change_24h_pct',
		change_7d: 'change_7d_pct',
		volume: 'volume_usd',
		as_of: 'cached_as_of'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const displayCoins = $derived(
		sortField ? sortRows(sortedCoins(), byPath(sortField), { direction: sortDirection }) : sortedCoins()
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	onMount(() => {
		load();
		const t = setInterval(() => {
			if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
			load();
		}, 60000);
		return () => clearInterval(t);
	});

	// Attribute values only take `{expression}`, not `{#if}` blocks, so the
	// breadth sub-line is assembled here.
	const breadthSub = $derived(
		'advancers / decliners' +
			(data?.market?.flat != null ? ` · ${data.market.flat} flat` : '') +
			(data?.market?.avg_change_24h != null
				? ` · avg ${fmtCryptoPct(data.market.avg_change_24h)}`
				: '')
	);
</script>

<PageHeader title="Crypto" description="Top coins by market cap — 24h / 7d moves, volume and breadth. Refreshes every 60s.">
	{#snippet actions()}
		{#if lastUpdated}
			<span class="text-xs text-muted-foreground">Updated {lastUpdated}</span>
		{/if}
		{#if data && data.unavailable}
			<StatusBadge tone="warn">cached</StatusBadge>
		{/if}
		<div class="flex items-end gap-2">
			<div class="grid gap-1">
				<Label for="crypto-top" class="text-[11px] text-muted-foreground">Top N</Label>
				<Select type="single" items={TOP_ITEMS} value={String(top)} onValueChange={pickTop}>
					<SelectTrigger id="crypto-top" size="sm" class="w-[80px]">
						<SelectValue />
					</SelectTrigger>
					<SelectContent>
						{#each TOP_ITEMS as it (it.value)}
							<SelectItem value={it.value}>{it.label}</SelectItem>
						{/each}
					</SelectContent>
				</Select>
			</div>
			<div class="grid gap-1">
				<Label for="crypto-sort" class="text-[11px] text-muted-foreground">Sort</Label>
				<Select type="single" items={SORT_ITEMS} bind:value={sort}>
					<SelectTrigger id="crypto-sort" size="sm" class="w-[110px]">
						<SelectValue />
					</SelectTrigger>
					<SelectContent>
						{#each SORT_ITEMS as it (it.value)}
							<SelectItem value={it.value}>{it.label}</SelectItem>
						{/each}
					</SelectContent>
				</Select>
			</div>
		</div>
		<Button size="sm" variant="secondary" onclick={load} disabled={loading}>
			{loading && data ? 'Refreshing…' : '↻ Refresh'}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<AsyncState loading={loading && !data} {error} retry={load} emptyWhen={!loading && !data}>
		{#snippet empty()}
			<EmptyState
				title="Crypto data unavailable"
				description="The overview did not return a snapshot — try again."
			/>
		{/snippet}

		{#if data}
			{#if data.unavailable}
				<p class="text-xs text-muted-foreground">
					{data.unavailable} of {data.top} coins temporarily unavailable — showing cached snapshot for
					them.
				</p>
			{/if}

			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
				<StatCard
					label="BTC 24h"
					value={data.market?.btc_change_24h == null
						? '—'
						: fmtCryptoPct(data.market.btc_change_24h)}
					tone={data.market?.btc_change_24h == null
						? 'neutral'
						: data.market.btc_change_24h >= 0
							? 'gain'
							: 'loss'}
					sub="Bitcoin"
				/>
				<StatCard
					label="ETH 24h"
					value={data.market?.eth_change_24h == null
						? '—'
						: fmtCryptoPct(data.market.eth_change_24h)}
					tone={data.market?.eth_change_24h == null
						? 'neutral'
						: data.market.eth_change_24h >= 0
							? 'gain'
							: 'loss'}
					sub="Ethereum"
				/>
				<StatCard
					label="Breadth"
					value="{data.market?.advancers ?? 0} / {data.market?.decliners ?? 0}"
					sub={breadthSub}
				/>
				<StatCard
					label="BTC volume share"
					value={data.market?.btc_volume_share_pct == null
						? '—'
						: fmtCryptoPct(data.market.btc_volume_share_pct)}
					sub="of top {top} volume"
				/>
			</div>

			<div class="grid gap-4 lg:grid-cols-2">
				<SectionCard title="Top gainers (24h)" flush>
					{#if (data.market?.top_gainers || []).length}
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Symbol</TableHead>
									<TableHead>Name</TableHead>
									<TableHead class="text-right">24h %</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each data.market.top_gainers as g (g.symbol)}
									<TableRow>
										<TableCell class="font-medium">{g.symbol}</TableCell>
										<TableCell class="text-xs">{g.name || ''}</TableCell>
										<TableCell class="tnum text-right text-gain">
											{fmtCryptoPct(g.change_24h_pct)}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					{:else}
						<EmptyState title="No gainers data" />
					{/if}
				</SectionCard>

				<SectionCard title="Top losers (24h)" flush>
					{#if (data.market?.top_losers || []).length}
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Symbol</TableHead>
									<TableHead>Name</TableHead>
									<TableHead class="text-right">24h %</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each data.market.top_losers as l (l.symbol)}
									<TableRow>
										<TableCell class="font-medium">{l.symbol}</TableCell>
										<TableCell class="text-xs">{l.name || ''}</TableCell>
										<TableCell class="tnum text-right text-loss">
											{fmtCryptoPct(l.change_24h_pct)}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					{:else}
						<EmptyState title="No losers data" />
					{/if}
				</SectionCard>
			</div>

			<SectionCard title="Top {top} coins" flush overflow="visible">
				{#if sortedCoins().length}
					<Table sticky>
						<TableHeader>
							<TableRow>
								<SortHeader column="rank" label="#" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="symbol_name" label="Symbol / Name" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="price" label="Price" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="change_24h" label="24h %" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="change_7d" label="7d %" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="volume" label="Volume (24h)" align="right" {sortKey} {sortDirection} onsort={onSort} />
								<SortHeader column="as_of" label="Data as of" {sortKey} {sortDirection} onsort={onSort} />
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each displayCoins as c (c.symbol)}
								<TableRow>
									<TableCell class="tnum text-right">{c.rank ?? '—'}</TableCell>
									<TableCell>
										<span class="font-semibold">{c.symbol}</span>
										<span class="ml-1 text-[11px] text-muted-foreground">{c.name || ''}</span>
									</TableCell>
									<TableCell class="tnum text-right">{fmtPrice(c.price)}</TableCell>
									<TableCell class={cn('tnum text-right', changeTone(c.change_24h_pct))}>
										{fmtCryptoPct(c.change_24h_pct)}
									</TableCell>
									<TableCell class={cn('tnum text-right', changeTone(c.change_7d_pct))}>
										{fmtCryptoPct(c.change_7d_pct)}
									</TableCell>
									<TableCell class="tnum text-right">{fmtVol(c.volume_usd)}</TableCell>
									<TableCell class="text-[11px]">
										{c.cached_as_of ? new Date(c.cached_as_of).toLocaleString() : '—'}
									</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				{:else}
					<EmptyState title="No coins to display" />
				{/if}
			</SectionCard>
		{/if}
	</AsyncState>
</div>
