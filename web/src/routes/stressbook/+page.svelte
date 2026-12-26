<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { fmtMoney, fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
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

	// ---- state (runes) ----
	let result = $state(null);
	let loading = $state(true);
	let running = $state(false);
	let error = $state('');
	let paper = $state(true);
	let customInput = $state('SPY -5%\nall stops gap through');

	const sectionTitle = 'Live-Book Stress Tests';
	const sectionSub =
		'Tail-risk desk for the CURRENT open book: what does a gap-down do to today\u2019s positions, not a historical backtest.';

	const ACCOUNT_ITEMS = [
		{ value: 'paper', label: 'Paper' },
		{ value: 'live', label: 'Live' }
	];

	async function loadDefaults() {
		error = '';
		loading = true;
		try {
			result = await api.stressbook(paper);
		} catch (e) {
			error = e.message || 'Failed to run stress tests.';
			result = null;
		} finally {
			loading = false;
		}
	}

	async function runCustom() {
		error = '';
		const scenarios = customInput
			.split('\n')
			.map((s) => s.trim())
			.filter(Boolean);
		if (!scenarios.length) return;
		running = true;
		try {
			result = await api.stressbookCustom({ paper, scenarios });
		} catch (e) {
			error = e.message || 'Failed to evaluate custom scenarios.';
		} finally {
			running = false;
		}
	}

	function runScenario(name) {
		customInput = name;
		runCustom();
	}

	// Severity is a MEANING (how bad is this tail?), so it maps to a tone:
	// critical/high are losses, moderate/low are attention, positive is a gain.
	function severity(s) {
		const pct = s?.projected_pnl_pct;
		if (pct == null) return { label: 'n/a', tone: 'muted' };
		if (pct <= -15) return { label: 'critical', tone: 'loss' };
		if (pct <= -8) return { label: 'high', tone: 'loss' };
		if (pct <= -3) return { label: 'moderate', tone: 'warn' };
		if (pct < 0) return { label: 'low', tone: 'warn' };
		return { label: 'gain', tone: 'gain' };
	}

	function barClass(s) {
		const pct = s?.projected_pnl_pct;
		if (pct == null) return 'bg-muted-foreground';
		if (pct <= -8) return 'bg-loss';
		if (pct < 0) return 'bg-warn';
		return 'bg-gain';
	}

	function barWidth(s) {
		const pct = Math.abs(s?.projected_pnl_pct ?? 0);
		return Math.min(100, Math.max(4, Math.round(pct * 3)));
	}

	function pctStr(v) {
		if (v === null || v === undefined || isNaN(v)) return '—';
		return `${v > 0 ? '+' : ''}${Number(v).toFixed(2)}%`;
	}

	function pnlTone(v) {
		if (v === null || v === undefined || isNaN(v)) return '';
		return v >= 0 ? 'text-gain' : 'text-loss';
	}

	const book = $derived(result?.book || null);
	const es = $derived(result?.expected_shortfall || null);

	onMount(() => loadDefaults());
</script>

<PageHeader title={sectionTitle} description={sectionSub}>
	{#snippet actions()}
		<Select
			type="single"
			items={ACCOUNT_ITEMS}
			value={paper ? 'paper' : 'live'}
			onValueChange={(v) => (paper = v === 'paper')}
		>
			<SelectTrigger id="stress-account" class="w-[110px]" aria-label="Account">
				<SelectValue />
			</SelectTrigger>
			<SelectContent>
				{#each ACCOUNT_ITEMS as it (it.value)}
					<SelectItem value={it.value}>{it.label}</SelectItem>
				{/each}
			</SelectContent>
		</Select>
		<Button onclick={loadDefaults} disabled={loading}>Run built-in scenarios</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<AsyncState loading={loading} {error} retry={loadDefaults} emptyWhen={!book}>
		{#snippet empty()}
			<EmptyState
				title={result?.note || 'No open book to stress'}
				description="Connect Alpaca keys (Settings → Alpaca) and open positions to see scenario projections."
			/>
		{/snippet}

		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<StatCard
				label="Open positions"
				value={book.n_positions}
				sub="gross exposure {fmtMoney(book.gross_exposure)}"
			/>
			<StatCard
				label="Equity"
				value={fmtMoney(result?.equity)}
				sub="net delta {fmtMoney(book.net_delta)}"
			/>
			<StatCard
				label="Total invested"
				value={fmtMoney(book.total_invested)}
				sub="{book.n_positions} open names"
			/>
			{#if es}
				<StatCard
					label="Expected shortfall (tail)"
					value={pctStr(es.projected_pnl_pct)}
					tone="loss"
					sub="{fmtMoney(es.projected_pnl)} · mean of {es.n_scenarios} losing scenarios"
				/>
			{/if}
		</div>

		{#if book.name_concentration?.length}
			<div class="rounded-lg border border-warn/30 bg-warn/12 p-3 text-sm text-warn">
				{#each book.name_concentration as a (a.symbol)}{a.message}{/each}
			</div>
		{/if}

		<SectionCard title="Scenario table — projected P&amp;L on today's book" flush>
			{#snippet actions()}
				<StatusBadge tone="info">best-effort betas &amp; stop distances</StatusBadge>
			{/snippet}
			<Table>
				<TableHeader>
					<TableRow>
						<TableHead>Scenario</TableHead>
						<TableHead class="text-right">Projected P&amp;L</TableHead>
						<TableHead class="text-right">% of equity</TableHead>
						<TableHead class="text-right">Positions at risk</TableHead>
						<TableHead class="w-[120px]">Severity</TableHead>
						<TableHead>Note</TableHead>
					</TableRow>
				</TableHeader>
				<TableBody>
					{#each result?.scenarios || [] as s, i (i)}
						{@const sev = severity(s)}
						<TableRow>
							<TableCell>
								<div class="flex items-center gap-2">
									<span>{s.name}</span>
									<Button
										size="xs"
										variant="secondary"
										onclick={() => runScenario(s.name)}
										aria-label="Re-run scenario {s.name}"
									>
										Run
									</Button>
								</div>
							</TableCell>
							<TableCell class={cn('tnum text-right', pnlTone(s.projected_pnl))}>
								{fmtMoney(s.projected_pnl)}
							</TableCell>
							<TableCell class={cn('tnum text-right', pnlTone(s.projected_pnl_pct))}>
								{pctStr(s.projected_pnl_pct)}
							</TableCell>
							<TableCell class="tnum text-right">{s.positions_at_risk}</TableCell>
							<TableCell>
								<div class="flex items-center gap-2">
									<StatusBadge tone={sev.tone}>{sev.label}</StatusBadge>
									<div class="h-1.5 min-w-[40px] flex-1 overflow-hidden rounded-full bg-muted">
										<div
											class={cn('h-full rounded-full', barClass(s))}
											style="width:{barWidth(s)}%"
										></div>
									</div>
								</div>
							</TableCell>
							<TableCell class="max-w-[340px] whitespace-normal text-[11px] text-muted-foreground">
								{s.note}
							</TableCell>
						</TableRow>
					{/each}
				</TableBody>
			</Table>
		</SectionCard>

		{#if book.sector_exposure?.sectors?.length}
			<SectionCard title="Sector exposure (context)">
				<div class="flex flex-wrap gap-2">
					{#each book.sector_exposure.sectors as sec (sec.sector)}
						<span title="{sec.sector}: {fmtMoney(sec.market_value)}">
							<StatusBadge tone={sec.alert ? 'loss' : 'muted'}>
								{sec.sector} {fmtNum(sec.pct, 1)}%
							</StatusBadge>
						</span>
					{/each}
				</div>
			</SectionCard>
		{/if}

		<SectionCard title="Custom scenario">
			<p class="mb-3 text-xs text-muted-foreground">
				One scenario per line — e.g. <code>SPY -5%</code>, <code>crash -20%</code>, <code
					>rates +100bp</code
				>, <code>all stops gap through</code>. Each is parsed best-effort and projected onto the
				current book.
			</p>
			<div class="grid gap-2">
				<Label for="stress-custom">Scenarios</Label>
				<Textarea
					id="stress-custom"
					bind:value={customInput}
					rows="3"
					class="font-mono"
					placeholder={'SPY -5%\ncrash -20%\nall stops gap through'}
				/>
			</div>
			<div class="mt-3 flex flex-wrap items-center gap-3">
				<Button onclick={runCustom} disabled={running || !customInput.trim()}>
					{running ? 'Evaluating…' : 'Evaluate custom scenarios'}
				</Button>
				<Button variant="secondary" onclick={loadDefaults} disabled={loading}>
					Reset to defaults
				</Button>
			</div>
		</SectionCard>

		{#if result?.note}
			<p class="text-xs text-muted-foreground">{result.note}</p>
		{/if}
	</AsyncState>
</div>
