<script>
	/**
	 * Watchlists — persistent themed lists with live AI scores and trigger alerts.
	 *
	 * Migrated onto the design system: two-column SectionCard layout, shadcn Table
	 * for the symbol roster, StatusBadge tones for triggers (the trigger→tone map
	 * is the semantic vocabulary, replacing six hand-picked rgba triples), and an
	 * AlertDialog for the destructive delete. The one colour that stays inline is
	 * each list's own user-chosen dot, which is data, not a design token.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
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
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { cn } from '$lib/utils.js';

	let watchlists = $state([]);
	let selected = $state(null);
	let error = $state('');
	let loading = $state(true);
	let alertsLoading = $state(false);
	let alertsData = $state([]);

	// create
	let newName = $state('');
	let newSymbols = $state('');
	let creating = $state(false);

	// rename
	let renaming = $state(false);
	let renameValue = $state('');

	// add symbol
	let addSymbolInput = $state('');
	let addingSym = $state(false);

	// delete confirmation (was a native confirm())
	let deleteOpen = $state(false);
	let pendingDelete = $state(null);

	const DEFAULT_WATCHLIST = 'My Watchlist';
	const DEFAULT_SYMBOLS = ['SPY', 'AAPL', 'NVDA', 'MSFT'];

	onMount(() => {
		loadWatchlists();
	});

	async function loadWatchlists() {
		loading = true;
		error = '';
		try {
			const body = await api.watchlists.list();
			let list = body.watchlists || [];
			if (list.length === 0) {
				// seed a default watchlist when none exist
				await api.watchlists.create({ name: DEFAULT_WATCHLIST, symbols: DEFAULT_SYMBOLS });
				const seeded = await api.watchlists.list();
				list = seeded.watchlists || [];
			}
			watchlists = list;
			if (!selected || !list.some((w) => w.name === selected.name)) {
				selected = list[0] || null;
			}
			if (selected) await refreshAlerts(selected.name, false);
		} catch (e) {
			error = e.message || String(e);
		} finally {
			loading = false;
		}
	}

	async function selectWatchlist(w) {
		selected = w;
		await refreshAlerts(w.name, false);
	}

	async function createWatchlist() {
		const name = newName.trim();
		if (!name) return;
		creating = true;
		error = '';
		try {
			const symbols = newSymbols
				.split(',')
				.map((s) => s.trim().toUpperCase())
				.filter(Boolean);
			await api.watchlists.create({ name, symbols });
			newName = '';
			newSymbols = '';
			const body = await api.watchlists.list();
			watchlists = body.watchlists || [];
			const created = watchlists.find((w) => w.name === name);
			if (created) await selectWatchlist(created);
		} catch (e) {
			error = e.message || String(e);
		} finally {
			creating = false;
		}
	}

	function askDelete(w) {
		pendingDelete = w;
		deleteOpen = true;
	}

	async function confirmDelete() {
		const w = pendingDelete;
		deleteOpen = false;
		pendingDelete = null;
		if (!w) return;
		error = '';
		try {
			await api.watchlists.del(w.name);
			const body = await api.watchlists.list();
			watchlists = body.watchlists || [];
			if (selected && selected.name === w.name) selected = watchlists[0] || null;
			if (selected) await refreshAlerts(selected.name, false);
		} catch (e) {
			error = e.message || String(e);
		}
	}

	async function startRename() {
		if (!selected) return;
		renameValue = selected.name;
		renaming = true;
	}

	async function submitRename() {
		const newName = renameValue.trim();
		if (!selected || !newName) {
			renaming = false;
			return;
		}
		error = '';
		try {
			await api.watchlists.rename(selected.name, newName);
			const body = await api.watchlists.list();
			watchlists = body.watchlists || [];
			selected = watchlists.find((w) => w.name === newName) || selected;
			renaming = false;
		} catch (e) {
			error = e.message || String(e);
			renaming = false;
		}
	}

	async function addSymbol(sym) {
		const symbol = (sym || '').trim().toUpperCase();
		if (!symbol || !selected) return;
		addingSym = true;
		error = '';
		try {
			await api.watchlists.addSymbol(selected.name, symbol);
			addSymbolInput = '';
			await reloadSelected();
		} catch (e) {
			error = e.message || String(e);
		} finally {
			addingSym = false;
		}
	}

	async function removeSymbol(symbol) {
		if (!selected) return;
		error = '';
		try {
			await api.watchlists.removeSymbol(selected.name, symbol);
			await reloadSelected();
		} catch (e) {
			error = e.message || String(e);
		}
	}

	async function reloadSelected() {
		if (!selected) return;
		const body = await api.watchlists.list();
		watchlists = body.watchlists || [];
		selected = watchlists.find((w) => w.name === selected.name) || null;
		if (selected) await refreshAlerts(selected.name, false);
	}

	async function refreshAlerts(name, showLoader = true) {
		if (!name) return;
		if (showLoader) alertsLoading = true;
		error = '';
		try {
			const body = await api.watchlists.alerts(name);
			alertsData = body.symbols || [];
		} catch (e) {
			error = e.message || String(e);
		} finally {
			if (showLoader) alertsLoading = false;
		}
	}

	/** AI score → StatusBadge tone. Coarse on purpose: the tone states a meaning. */
	function scoreTone(v) {
		if (v == null) return 'muted';
		if (v >= 55) return 'gain';
		if (v >= 45) return 'muted';
		if (v >= 31) return 'warn';
		return 'loss';
	}

	/**
	 * Trigger → semantic tone. The old code carried a bg/border/color triple per
	 * trigger; the meaning is what mattered, so it is now one tone word:
	 * green = bullish setup, amber = caution/volume, red = overbought,
	 * info = near a 52-week extreme.
	 */
	function triggerTone(trigger) {
		switch (trigger) {
			case 'oversold':
			case 'breakout':
				return 'gain';
			case 'volume':
				return 'warn';
			case 'overbought':
				return 'loss';
			case 'low52':
			case 'high52':
				return 'info';
			default:
				return 'muted';
		}
	}

	function triggerLabel(t) {
		const labels = {
			oversold: 'RSI Oversold',
			overbought: 'RSI Overbought',
			breakout: 'Breakout',
			volume: 'Volume Spike',
			low52: 'Near 52W Low',
			high52: 'Near 52W High'
		};
		return labels[t] || t;
	}

	function fmtNum(v, d = 2) {
		if (v == null || Number.isNaN(v)) return '\u2014';
		return Number(v).toLocaleString(undefined, {
			minimumFractionDigits: d,
			maximumFractionDigits: d
		});
	}

	function symbolAlerts(symbol) {
		const row = alertsData.find((r) => r.symbol === symbol);
		return row ? row.alerts || [] : [];
	}

	function symbolPrice(symbol) {
		const row = alertsData.find((r) => r.symbol === symbol);
		return row ? row.price : null;
	}

	function symbolScore(symbol) {
		const row = alertsData.find((r) => r.symbol === symbol);
		return row ? row.score : null;
	}

	function alertCountFor(symbol) {
		return symbolAlerts(symbol).length;
	}

	/** Rows that actually carry at least one trigger — used by the detail panel. */
	const triggeredRows = $derived(alertsData.filter((row) => (row.alerts || []).length > 0));
</script>

<PageHeader
	title="Watchlists"
	description="Persistent, TradingView-style themed watchlists with live AI scores and trigger alerts."
/>

<div class="space-y-6">
	{#if error}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</p>
	{/if}

	<div class="grid items-start gap-4 lg:grid-cols-[260px_minmax(0,1fr)]">
		<!-- sidebar -->
		<SectionCard title="Watchlists">
			<AsyncState
				{loading}
				emptyWhen={!watchlists.length}
				rows={3}
				emptyTitle="No watchlists yet"
				emptyDescription="Create one below to start tracking symbols."
			>
				<ul class="flex flex-col gap-1">
					{#each watchlists as w (w.name)}
						<li>
							<button
								type="button"
								class={cn(
									'flex w-full items-center gap-2 rounded-md border px-2.5 py-2 text-left text-sm transition-colors',
									selected && selected.name === w.name
										? 'border-primary bg-accent'
										: 'border-transparent hover:bg-accent'
								)}
								aria-current={selected && selected.name === w.name ? 'true' : undefined}
								onclick={() => selectWatchlist(w)}
							>
								<span
									class="size-2.5 shrink-0 rounded-full"
									style="background:{w.color || 'var(--primary)'}"
									aria-hidden="true"
								></span>
								<span class="flex-1 truncate">{w.name}</span>
								<span class="tnum rounded-full bg-muted px-1.5 text-xs text-muted-foreground"
									>{w.symbols?.length || 0}</span
								>
							</button>
						</li>
					{/each}
				</ul>
			</AsyncState>

			<div class="mt-3.5 border-t pt-3">
				<div class="mb-2">
					<Label for="wl-new-name" class="mb-1">Create watchlist</Label>
					<Input id="wl-new-name" bind:value={newName} placeholder="e.g. Tech Momentum" />
				</div>
				<Input
					class="mb-2"
					bind:value={newSymbols}
					placeholder="Symbols (comma-sep), optional"
					aria-label="Symbols for the new watchlist"
				/>
				<Button class="w-full" size="sm" onclick={createWatchlist} disabled={creating || !newName.trim()}>
					{creating ? 'Creating…' : '+ Create'}
				</Button>
			</div>
		</SectionCard>

		<!-- main -->
		<SectionCard>
			{#snippet actions()}
				{#if selected}
					<div class="flex flex-wrap items-center gap-2">
						<Button size="sm" onclick={() => refreshAlerts(selected.name, true)} disabled={alertsLoading}>
							{alertsLoading ? 'Refreshing…' : '↻ Refresh alerts'}
						</Button>
						<Button variant="secondary" size="sm" onclick={startRename}>Rename</Button>
						<Button variant="destructive" size="sm" onclick={() => askDelete(selected)}>Delete</Button>
					</div>
				{/if}
			{/snippet}

			{#if selected}
				<div class="mb-3 flex items-center gap-2">
					<span
						class="size-3 rounded-full"
						style="background:{selected.color || 'var(--primary)'}"
						aria-hidden="true"
					></span>
					<h3 class="text-base font-semibold">{selected.name}</h3>
					<span class="text-xs text-muted-foreground">{selected.symbols?.length || 0} symbols</span>
				</div>

				{#if renaming}
					<div class="mb-3 flex items-center gap-2">
						<Label for="wl-rename" class="sr-only">New watchlist name</Label>
						<Input id="wl-rename" class="max-w-[220px]" bind:value={renameValue} />
						<Button size="sm" onclick={submitRename}>Save</Button>
						<Button variant="secondary" size="sm" onclick={() => (renaming = false)}>Cancel</Button>
					</div>
				{/if}

				<div class="mb-3 flex gap-2">
					<Input
						bind:value={addSymbolInput}
						placeholder="Add symbol, e.g. TSLA"
						aria-label="Add symbol to {selected.name}"
						onkeydown={(e) => {
							if (e.key === 'Enter') addSymbol(addSymbolInput);
						}}
					/>
					<Button
						size="sm"
						class="whitespace-nowrap"
						onclick={() => addSymbol(addSymbolInput)}
						disabled={addingSym || !addSymbolInput.trim()}
					>
						{addingSym ? 'Adding…' : '+ Add'}
					</Button>
				</div>

				{#if (selected.symbols || []).length === 0}
					<EmptyState title="No symbols yet" description="Add one above to start tracking it." />
				{:else}
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Symbol</TableHead>
								<TableHead class="text-right">Price</TableHead>
								<TableHead class="text-right">AI Score</TableHead>
								<TableHead>Alerts</TableHead>
								<TableHead class="w-16"></TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each selected.symbols as symbol (symbol)}
								<TableRow>
									<TableCell>
										<a class="font-mono font-semibold hover:underline" href={`/dive/${encodeURIComponent(symbol)}`}>
											{symbol}
										</a>
									</TableCell>
									<TableCell class="tnum text-right">{fmtNum(symbolPrice(symbol))}</TableCell>
									<TableCell class="text-right">
										{#if symbolScore(symbol) != null}
											<StatusBadge tone={scoreTone(symbolScore(symbol))} class="tnum">{symbolScore(symbol)}</StatusBadge>
										{:else}
											—
										{/if}
									</TableCell>
									<TableCell>
										{#if alertCountFor(symbol) === 0}
											<span class="text-xs text-muted-foreground">no triggers</span>
										{:else}
											<div class="flex flex-wrap gap-1">
												{#each symbolAlerts(symbol) as alert, i (alert.trigger + '|' + i)}
													<StatusBadge tone={triggerTone(alert.trigger)} title={alert.message}>
														{triggerLabel(alert.trigger)}
													</StatusBadge>
												{/each}
											</div>
										{/if}
									</TableCell>
									<TableCell class="text-right">
										<Button
											variant="secondary"
											size="sm"
											onclick={() => removeSymbol(symbol)}
											aria-label="Remove {symbol} from {selected.name}"
											title="Remove {symbol}"
										>
											✕
										</Button>
									</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				{/if}
			{:else}
				<EmptyState
					title="No watchlist selected"
					description="Select or create a watchlist to see its symbols and AI triggers."
				/>
			{/if}
		</SectionCard>
	</div>

	{#if triggeredRows.length}
		<SectionCard title="Trigger detail" description={selected?.name || ''}>
			<div class="flex max-h-80 flex-col gap-1.5 overflow-auto">
				{#each triggeredRows as row (row.symbol)}
					{#each row.alerts as alert, i (alert.trigger + '|' + i)}
						<div class="flex items-start gap-2 rounded-md border bg-muted/40 px-3 py-2 text-sm">
							<b class="font-mono whitespace-nowrap">{row.symbol}</b>
							<StatusBadge tone={triggerTone(alert.trigger)} class="shrink-0">
								{triggerLabel(alert.trigger)}
							</StatusBadge>
							<span class="text-muted-foreground">{alert.message}</span>
						</div>
					{/each}
				{/each}
			</div>
		</SectionCard>
	{/if}
</div>

<AlertDialog bind:open={deleteOpen}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Delete watchlist?</AlertDialogTitle>
			<AlertDialogDescription>
				“{pendingDelete?.name}” and its {pendingDelete?.symbols?.length || 0} symbols will be removed. This cannot be
				undone.
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction onclick={confirmDelete}>Delete</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>
