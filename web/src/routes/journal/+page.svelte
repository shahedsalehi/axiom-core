<script>
	/**
	 * Trade Journal — log what you actually traded.
	 *
	 * Migrated onto the design system: two-column SectionCard layout, StatCards for
	 * journal stats, shadcn Table for the trade list, StatusBadge for the coach
	 * finding severities (the old .coach-badge rules were three hex triples) and
	 * AsyncState for the loaded/empty trade list.
	 */
	import { onMount, tick } from 'svelte';
	import { page } from '$app/state';
	import { afterNavigate } from '$app/navigation';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { fmtMoney, fmtPct, fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';

	let trades = $state([]);
	let stats = $state(null);
	let loaded = $state(false);
	let error = $state('');
	let info = $state('');
	let insights = $state([]);
	let adding = $state(false);

	// form
	let f = $state({ symbol: '', instrument: 'stock', side: 'long', entry: '', exit: '', qty: 1, strike: '', expiry: '', risk: '', setup: '', notes: '' });

	function getFocusId() {
		try { return new URL(page.url).searchParams.get('focus'); } catch { try { return new URL(window.location.href).searchParams.get('focus'); } catch { return null; } }
	}
	function applyFocus() {
		const fid = getFocusId();
		if (!fid) return;
		tick().then(() => {
			const el = document.getElementById('journal-' + fid);
			if (el) { el.scrollIntoView({ behavior: 'smooth', block: 'center' }); el.classList.add('focus-highlight'); setTimeout(() => el.classList.remove('focus-highlight'), 2500); }
		});
	}

	async function load() {
		try {
			const r = await api.journal.list();
			trades = r.trades || [];
			stats = r.stats || null;
			loaded = true;
			applyFocus();
		} catch (e) {
			error = e.message;
		}
	}

	async function add() {
		if (!f.symbol.trim() || f.entry === '' || f.exit === '') {
			error = 'Symbol, entry and exit are required.';
			return;
		}
		error = '';
		adding = true;
		try {
			const payload = {
				symbol: f.symbol.trim().toUpperCase(),
				instrument: f.instrument,
				side: f.side,
				entry: parseFloat(f.entry),
				exit: parseFloat(f.exit),
				qty: parseFloat(f.qty) || 1
			};
			if (f.strike !== '') payload.strike = parseFloat(f.strike);
			if (f.expiry) payload.expiry = f.expiry;
			if (f.risk !== '') payload.risk = parseFloat(f.risk);
			if (f.setup) payload.setup = f.setup;
			if (f.notes) payload.notes = f.notes;
			await api.journal.add(payload);
			f = { symbol: '', instrument: 'stock', side: 'long', entry: '', exit: '', qty: 1, strike: '', expiry: '', risk: '', setup: '', notes: '' };
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			adding = false;
		}
	}

	async function del(id) {
		try {
			await api.journal.del(id);
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	async function genInsights() {
		error = '';
		try {
			const r = await api.journal.insights();
			insights = r.insights || [];
			info = r.added_to_knowledge ? `Pushed ${r.added_to_knowledge} insight(s) to the agent knowledge base.` : 'No insights yet (need ≥3 trades).';
		} catch (e) {
			error = e.message;
		}
	}

	// AI Coach (#18)
	let coach = $state(null);
	let coachLoading = $state(false);
	let coachError = $state('');
	let coachOpen = $state(false);

	function toggleCoach() {
		coachOpen = !coachOpen;
	}

	async function runCoach() {
		coachError = '';
		coachLoading = true;
		coachOpen = true;
		try {
			const res = await fetch(`/api/coach?days=30`, { headers: { 'Content-Type': 'application/json' } });
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			coach = await res.json();
		} catch (e) {
			coachError = e.message || 'Failed to run coaching report.';
		} finally {
			coachLoading = false;
		}
	}

	function missing(v) {
		return v === null || v === undefined || (typeof v === 'number' && Number.isNaN(v));
	}

	/** Coach severity → StatusBadge tone. high = loss, medium = warn, else info. */
	function sevTone(sev) {
		return sev === 'high' ? 'loss' : sev === 'medium' ? 'warn' : 'info';
	}

	// afterNavigate registers via onMount internally, so it must be called during
	// component initialisation — calling it from inside an onMount callback throws
	// lifecycle_outside_component. Keep it at the top level.
	afterNavigate(() => applyFocus());
	onMount(() => { load(); });

	/** P&L-shaped value → StatCard tone, so colour only ever means gain/loss. */
	function pnlTone(v) {
		if (missing(v)) return 'neutral';
		return v >= 0 ? 'gain' : 'loss';
	}
</script>

<PageHeader
	title="Trade Journal"
	description="Log what you actually traded. Stats by setup / instrument / symbol feed back into the agent knowledge base so the LLM learns what works for you."
/>

<div class="space-y-6">
	<!-- AI Coach (#18) -->
	<SectionCard title="AI Coach">
		{#snippet actions()}
			<div class="flex items-center gap-2">
				<Button
					variant="ghost"
					size="icon-sm"
					onclick={toggleCoach}
					aria-expanded={coachOpen}
					aria-label={coachOpen ? 'Collapse AI Coach' : 'Expand AI Coach'}
				>
					<svg
						class={cn('size-4 transition-transform', coachOpen && 'rotate-180')}
						viewBox="0 0 24 24"
						fill="none"
						stroke="currentColor"
						stroke-width="2.2"
						stroke-linecap="round"
						stroke-linejoin="round"
						aria-hidden="true"
					><path d="m6 9 6 6 6-6" /></svg
					>
				</Button>
				<Button onclick={runCoach} disabled={coachLoading}>
					{coachLoading ? 'Analysing…' : 'Run coaching report'}
				</Button>
			</div>
		{/snippet}

		{#if coachOpen}
			<p class="mb-3 text-xs text-muted-foreground">
				Behavioral leaks (revenge trading, cutting winners early, overtrading) with concrete evidence — improving the
				trader, not just the strategies.
			</p>

			{#if coachError}
				<p class="mb-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
					{coachError}
				</p>
			{/if}

			{#if coach}
				{#if coach.note}
					<p class="mb-3 text-xs text-muted-foreground">{coach.note}</p>
				{/if}

				{#if coach.stats?.n_trades}
					<div class="mb-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
						<StatCard label="Trades" value={coach.stats.n_trades} sub="analyzed" />
						<StatCard label="Win rate" value={fmtPct(coach.stats.overall_win_rate)} sub="overall" />
						<StatCard label="Avg R" value={fmtNum(coach.stats.avg_r, 2)} sub="per trade" />
						<StatCard label="Revenge" value={coach.stats.revenge_count ?? 0} tone={coach.stats.revenge_count ? 'warn' : 'neutral'} sub="trades" />
						<StatCard
							label="Early exits"
							value={coach.stats.early_exit_count ?? 0}
							tone={coach.stats.early_exit_count ? 'warn' : 'neutral'}
							sub="winners < 1R"
						/>
					</div>
				{/if}

				{#if coach.coach_note}
					<div class="mb-3 rounded-md border border-l-[3px] border-border border-l-primary bg-muted/40 px-3 py-2.5 text-sm leading-relaxed">
						{coach.coach_note}
					</div>
				{/if}

				{#if coach.findings?.length}
					<div class="grid gap-2">
						{#each coach.findings as finding (finding.title)}
							<div class="rounded-md border bg-muted/40 px-2.5 py-2">
								<div class="flex flex-wrap items-center gap-2">
									<StatusBadge tone={sevTone(finding.severity)}>{finding.severity}</StatusBadge>
									<strong class="text-sm">{finding.title}</strong>
								</div>
								<div class="mt-1 text-xs">{finding.evidence}</div>
								{#if finding.trades?.length}
									<div class="mt-1.5 text-[11px] text-muted-foreground">
										{finding.trades.length} reference trade(s): {finding.trades
											.map((t) => `${t.symbol ?? '?'} ${t.date ?? ''}`)
											.join(', ')}
									</div>
								{/if}
							</div>
						{/each}
					</div>
				{:else if coach.stats?.n_trades}
					<p class="text-xs text-muted-foreground">No behavioral leaks found in this window — nice discipline.</p>
				{:else}
					<p class="text-xs text-muted-foreground">Log a few trades, then run the coaching report.</p>
				{/if}
			{:else if !coachLoading}
				<p class="text-xs text-muted-foreground">
					Press “Run coaching report” to analyze your journal for behavioral leaks.
				</p>
			{/if}
		{/if}
	</SectionCard>

	{#if error}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</p>
	{/if}
	{#if info}
		<p class="rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain">{info}</p>
	{/if}

	<div class="grid items-start gap-4 xl:grid-cols-[380px_minmax(0,1fr)]">
		<!-- Log a trade -->
		<SectionCard title="Log a trade">
			<div class="mb-3.5">
				<div class="mb-2 border-b pb-1 text-[11.5px] font-semibold uppercase tracking-wider text-muted-foreground">
					Trade
				</div>
				<div class="grid grid-cols-3 gap-2.5">
					<div>
						<Label for="j-symbol" class="mb-1">Symbol</Label>
						<Input id="j-symbol" bind:value={f.symbol} placeholder="SPY" />
					</div>
					<div>
						<Label for="j-instrument" class="mb-1">Instrument</Label>
						<select
							id="j-instrument"
							bind:value={f.instrument}
							class="h-8 w-full rounded-lg border border-input bg-transparent px-2 text-sm"
						>
							<option value="stock">Stock</option>
							<option value="etf">ETF</option>
							<option value="call">Call</option>
							<option value="put">Put</option>
						</select>
					</div>
					<div>
						<Label for="j-side" class="mb-1">Side</Label>
						<select
							id="j-side"
							bind:value={f.side}
							class="h-8 w-full rounded-lg border border-input bg-transparent px-2 text-sm"
						>
							<option value="long">Long</option>
							<option value="short">Short</option>
						</select>
					</div>
					<div class="col-span-3">
						<Label for="j-qty" class="mb-1">Qty (shares/contracts)</Label>
						<Input id="j-qty" type="number" bind:value={f.qty} />
					</div>
				</div>
			</div>

			<div class="mb-3.5">
				<div class="mb-2 border-b pb-1 text-[11.5px] font-semibold uppercase tracking-wider text-muted-foreground">
					Pricing
				</div>
				<div class="grid grid-cols-2 gap-2.5">
					<div>
						<Label for="j-entry" class="mb-1">Entry</Label>
						<Input id="j-entry" type="number" step="any" bind:value={f.entry} />
					</div>
					<div>
						<Label for="j-exit" class="mb-1">Exit</Label>
						<Input id="j-exit" type="number" step="any" bind:value={f.exit} />
					</div>
					<div>
						<Label for="j-strike" class="mb-1">Strike</Label>
						<Input id="j-strike" type="number" step="any" bind:value={f.strike} />
					</div>
					<div>
						<Label for="j-expiry" class="mb-1">Expiry</Label>
						<Input id="j-expiry" type="date" bind:value={f.expiry} />
					</div>
				</div>
			</div>

			<div class="mb-2">
				<div class="mb-2 border-b pb-1 text-[11.5px] font-semibold uppercase tracking-wider text-muted-foreground">
					Risk &amp; context
				</div>
				<div class="grid grid-cols-2 gap-2.5">
					<div>
						<Label for="j-risk" class="mb-1">Risk $</Label>
						<Input id="j-risk" type="number" step="any" bind:value={f.risk} />
					</div>
					<div>
						<Label for="j-setup" class="mb-1">Setup tag</Label>
						<Input id="j-setup" bind:value={f.setup} placeholder="e.g. gap-up, 50d pullback" />
					</div>
				</div>
				<div class="mt-2.5">
					<Label for="j-notes" class="mb-1">Notes</Label>
					<Textarea id="j-notes" rows="4" bind:value={f.notes} placeholder="why you took it, mistakes…" />
				</div>
			</div>
			<Button class="mt-2 w-full" onclick={add} disabled={adding}>{adding ? 'Logging…' : 'Log trade'}</Button>
		</SectionCard>

		<div class="space-y-4">
			{#if stats}
				<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
					<StatCard label="Trades" value={stats.n} sub="journaled" />
					<StatCard
						label="Net P&L"
						value={fmtMoney(stats.net_pnl)}
						tone={pnlTone(stats.net_pnl)}
						sub="expectancy {fmtMoney(stats.expectancy_per_trade)}/trade"
					/>
					<StatCard label="Win rate" value={fmtPct(stats.win_rate)} sub="profit factor {fmtNum(stats.profit_factor, 2)}" />
					<StatCard label="Avg R" value={fmtNum(stats.avg_r, 2)} sub="avg loss {fmtMoney(stats.avg_loss)}" />
				</div>
			{/if}

			<SectionCard title="By setup">
				{#snippet actions()}
					<Button
						variant="secondary"
						size="sm"
						onclick={genInsights}
						disabled={trades.length === 0}
						title={trades.length === 0
							? 'Log at least one trade first'
							: 'Generate insights from your setups and push them to the knowledge base'}
					>
						Generate insights → knowledge base
					</Button>
				{/snippet}

				{#if insights.length}
					<div class="mb-3 space-y-1.5">
						{#each insights as ins (ins)}
							<div class="rounded-md border bg-muted/40 px-2.5 py-2 text-xs">{ins}</div>
						{/each}
					</div>
				{/if}

				{#if stats?.by_setup?.length}
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Setup</TableHead>
								<TableHead class="text-right">N</TableHead>
								<TableHead class="text-right">Win %</TableHead>
								<TableHead class="text-right">Net</TableHead>
								<TableHead class="text-right">PF</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each stats.by_setup as s (s.group)}
								<TableRow>
									<TableCell>{s.group}</TableCell>
									<TableCell class="tnum text-right">{s.n}</TableCell>
									<TableCell class="tnum text-right">{fmtPct(s.win_rate)}</TableCell>
									<TableCell class={cn('tnum text-right', s.net >= 0 ? 'text-gain' : 'text-loss')}>{fmtMoney(s.net)}</TableCell>
									<TableCell class="tnum text-right">{fmtNum(s.profit_factor, 2)}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				{:else}
					<p class="text-xs text-muted-foreground">No setup breakdown yet — log trades with a setup tag.</p>
				{/if}
			</SectionCard>

			<SectionCard title="Recent trades" description={trades.length ? `${trades.length} logged` : ''} flush>
				<AsyncState
					loading={!loaded && !error}
					error={error && !loaded ? error : ''}
					emptyWhen={loaded && !trades.length}
					rows={3}
					retry={load}
				>
					{#snippet empty()}
						<EmptyState
							title="No trades logged yet"
							description="Log your first trade to start the learning loop — your stats, setup breakdown and AI coaching populate automatically."
						/>
					{/snippet}

					<div class="max-h-[480px] overflow-auto">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Date</TableHead>
									<TableHead>Symbol</TableHead>
									<TableHead>Inst</TableHead>
									<TableHead>Side</TableHead>
									<TableHead class="text-right">Entry</TableHead>
									<TableHead class="text-right">Exit</TableHead>
									<TableHead class="text-right">P&amp;L</TableHead>
									<TableHead class="text-right">R</TableHead>
									<TableHead>Setup</TableHead>
									<TableHead class="w-10"></TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each trades as t (t.id)}
									<TableRow id={"journal-" + t.id}>
										<TableCell class="tnum">{t.date}</TableCell>
										<TableCell class="font-mono font-semibold">{t.symbol}</TableCell>
										<TableCell>{t.instrument}</TableCell>
										<TableCell>{t.side}</TableCell>
										<TableCell class="tnum text-right">{fmtNum(t.entry, 2)}</TableCell>
										<TableCell class="tnum text-right">{fmtNum(t.exit, 2)}</TableCell>
										<TableCell class={cn('tnum text-right', t.pnl >= 0 ? 'text-gain' : 'text-loss')}>
											{fmtMoney(t.pnl)}
										</TableCell>
										<TableCell class="tnum text-right">{t.r_multiple ?? '—'}</TableCell>
										<TableCell class="text-xs">{t.setup}</TableCell>
										<TableCell class="text-right">
											<Button
												variant="ghost"
												size="icon-xs"
												onclick={() => del(t.id)}
												aria-label="Delete trade {t.symbol} from {t.date}"
												title="Delete trade"
											>
												✕
											</Button>
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				</AsyncState>
			</SectionCard>
		</div>
	</div>
</div>

<style>
	/* The only page-local rule kept: the scroll-into-view pulse for a focused
	   trade (deep link `?focus=<id>`). It reads tokens, it does not restate them. */
	:global(.focus-highlight) {
		outline: 2px solid var(--primary);
		background: color-mix(in oklab, var(--primary) 12%, transparent) !important;
	}
</style>
