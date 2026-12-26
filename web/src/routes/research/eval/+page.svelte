<script>
	/**
	 * Evaluation — the decision-level grid.
	 *
	 * A prompt change is only an improvement if it scores better on the same cells. This page
	 * runs the debate prompts over a ticker x date grid, then shows the outcome per cell and a
	 * summary (hit rate, average alpha) that names its own sample size.
	 *
	 * The numbers are deliberately plain: entry is the first close AFTER the decision date,
	 * exit is +N sessions, and alpha is against the symbol's regional benchmark. `pending` is
	 * not a failure — the hold window has not traded yet.
	 */
	import { onMount, onDestroy } from 'svelte';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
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

	let symbols = $state('SPY, QQQ, RY.TO');
	let start = $state(oneMonthAgo());
	let end = $state(threeWeeksAgo());
	let everyDays = $state(7);
	let horizonDays = $state(5);
	let benchmark = $state('');

	let runs = $state([]);
	let run = $state(null);
	let error = $state('');
	let starting = $state(false);
	let loadingRun = $state(false);
	let settling = $state(false);
	let settlement = $state(null);
	let baselineId = $state('');
	let comparison = $state(null);
	let comparing = $state(false);
	let pollTimer = null;

	function oneMonthAgo() {
		const d = new Date();
		d.setDate(d.getDate() - 45);
		return d.toISOString().slice(0, 10);
	}
	function threeWeeksAgo() {
		const d = new Date();
		d.setDate(d.getDate() - 21);
		return d.toISOString().slice(0, 10);
	}

	const summary = $derived(run?.summary ?? null);
	const running = $derived(run?.status === 'running' || run?.status === 'queued');
	const hasPending = $derived(run?.cells?.some((cell) => cell.status === 'pending_future' && cell.evidence_sha && cell.side != null));

	async function loadRuns() {
		try {
			const data = await api.agentEvalRuns(15);
			runs = data.runs || [];
		} catch (e) {
			error = e.message;
		}
	}

	async function openRun(runId) {
		loadingRun = true;
		try {
			run = await api.agentEvalRun(runId);
			error = '';
		} catch (e) {
			error = e.message;
		} finally {
			loadingRun = false;
		}
	}

	async function launch() {
		starting = true;
		error = '';
		try {
			const list = symbols
				.split(',')
				.map((s) => s.trim().toUpperCase())
				.filter(Boolean);
			const started = await api.agentEvalStart({
				symbols: list,
				start,
				end,
				every_days: Number(everyDays),
				horizon_days: Number(horizonDays),
				benchmark: benchmark.trim()
			});
			await loadRuns();
			await openRun(started.run_id);
		} catch (e) {
			error = e.message;
		} finally {
			starting = false;
		}
	}

	async function settlePending() {
		const id = run.run_id;
		settling = true;
		error = '';
		try {
			const result = await api.agentEvalSettle(id);
			if (result.settled) comparison = null;
			if (run?.run_id === id) {
				run = result.run;
				settlement = { id, count: result.settled };
			}
			await loadRuns();
		} catch (e) {
			error = e.message;
		} finally {
			settling = false;
		}
	}

	const pairLabels = {
		matched: 'Matched', duplicate: 'Duplicate decision', unpaired: 'Missing from one grid',
		unscored: 'Awaiting scores', different_evidence: 'Different decision evidence',
		different_outcome: 'Different scoring data or window'
	};

	function setBaseline() {
		baselineId = run.run_id;
		comparison = null;
	}

	async function compareRuns() {
		const baseline = baselineId;
		const candidate = run.run_id;
		comparing = true;
		error = '';
		try {
			const result = await api.agentEvalCompare(baseline, candidate);
			if (baseline === baselineId && candidate === run?.run_id) comparison = { candidate, result };
		} catch (e) {
			error = e.message;
		} finally {
			comparing = false;
		}
	}

	// Poll only while the initial grid is running.
	function schedulePoll() {
		if (pollTimer) clearTimeout(pollTimer);
		if (!run || !running) return;
		pollTimer = setTimeout(async () => {
			await openRun(run.run_id);
			schedulePoll();
		}, 3000);
	}

	$effect(() => {
		if (run?.run_id && run.status) schedulePoll();
	});

	onMount(() => {
		loadRuns();
	});
	onDestroy(() => {
		if (pollTimer) clearTimeout(pollTimer);
	});

	function stanceTone(stance) {
		if (stance === 'bullish') return 'gain';
		if (stance === 'bearish') return 'loss';
		return 'muted';
	}

	function cellTone(cell) {
		if (cell.status === 'error') return 'loss';
		if (cell.status === 'pending_future' || cell.status === 'pending') return 'info';
		if (cell.hit === true || cell.hit === 1) return 'gain';
		if (cell.hit === false || cell.hit === 0) return 'loss';
		return 'muted';
	}

	function cellLabel(cell) {
		if (cell.status === 'error') return 'error';
		if (cell.status === 'pending_future' || cell.status === 'pending') return 'pending';
		if (cell.hit === true || cell.hit === 1) return 'hit';
		if (cell.hit === false || cell.hit === 0) return 'miss';
		return 'flat';
	}

	function pct(value) {
		if (value === null || value === undefined) return '—';
		const n = Number(value);
		return `${n > 0 ? '+' : ''}${fmtNum(n, 2)}%`;
	}

	function toneFor(value) {
		if (value === null || value === undefined) return 'text-muted-foreground';
		return Number(value) > 0 ? 'text-gain' : Number(value) < 0 ? 'text-loss' : 'text-muted-foreground';
	}
</script>

<PageHeader
	title="Evaluation"
	description="Score the debate prompts over a ticker and date grid: entry at the first close after each decision, alpha against the regional benchmark. A grid is a sample, so read the hit rate with its cell count."
>
	{#snippet actions()}
		<Button onclick={launch} disabled={starting}>
			{starting ? 'Starting…' : 'Run grid'}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</div>
	{/if}

	<SectionCard title="Grid" description="A cell is one symbol on one decision date. Keep the grid under 200 cells.">
		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-5">
			<div class="lg:col-span-2">
				<Label for="eval-symbols" class="text-xs text-muted-foreground">Symbols</Label>
				<Input id="eval-symbols" bind:value={symbols} placeholder="SPY, QQQ, RY.TO" />
			</div>
			<div>
				<Label for="eval-start" class="text-xs text-muted-foreground">Start</Label>
				<Input id="eval-start" type="date" bind:value={start} />
			</div>
			<div>
				<Label for="eval-end" class="text-xs text-muted-foreground">End</Label>
				<Input id="eval-end" type="date" bind:value={end} />
			</div>
			<div>
				<Label for="eval-every" class="text-xs text-muted-foreground">Every (days)</Label>
				<Input id="eval-every" type="number" min="1" max="30" bind:value={everyDays} />
			</div>
			<div>
				<Label for="eval-horizon" class="text-xs text-muted-foreground">Hold (sessions)</Label>
				<Input id="eval-horizon" type="number" min="1" max="60" bind:value={horizonDays} />
			</div>
			<div class="lg:col-span-2">
				<Label for="eval-bench" class="text-xs text-muted-foreground">Benchmark (optional)</Label>
				<Input id="eval-bench" bind:value={benchmark} placeholder="SPY / XIU.TO — defaults by region" />
			</div>
		</div>
	</SectionCard>

	{#if run}
		<SectionCard title="Compare evaluations" description={baselineId ? `Baseline ${baselineId} · selected ${run.run_id}` : 'Select a finished grid as the baseline.'}>
			{#snippet actions()}
				<Button size="sm" variant="outline" onclick={setBaseline} disabled={run.status !== 'done' || baselineId === run.run_id}>Use as baseline</Button>
				{#if baselineId && baselineId !== run.run_id}
					<Button size="sm" onclick={compareRuns} disabled={comparing || run.status !== 'done'}>{comparing ? 'Comparing…' : 'Compare to baseline'}</Button>
				{/if}
			{/snippet}
			{#if comparison?.candidate === run.run_id}
				{@const result = comparison.result}
				<div class="mb-3 flex flex-wrap items-center gap-2" role="status">
					<StatusBadge tone={result.matched ? 'info' : 'warn'}>{result.matched} matched {result.matched === 1 ? 'decision' : 'decisions'}</StatusBadge>
					{#if result.matched}
						<span class="tnum text-xs">Mean alpha {pct(result.baseline_mean_alpha)} → {pct(result.candidate_mean_alpha)} · {fmtNum(result.mean_delta_pp, 3)} pp change</span>
					{/if}
				</div>
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Symbol</TableHead><TableHead>Decision date</TableHead><TableHead>Comparison</TableHead>
							<TableHead class="text-right">Baseline alpha</TableHead><TableHead class="text-right">Selected alpha</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each result.pairs as pair (`${pair.symbol}:${pair.decision_date}`)}
							<TableRow>
								<TableCell>{pair.symbol}</TableCell><TableCell>{pair.decision_date}</TableCell><TableCell>{pairLabels[pair.status]}</TableCell>
								<TableCell class="text-right tnum">{pct(pair.baseline_alpha)}</TableCell><TableCell class="text-right tnum">{pct(pair.candidate_alpha)}</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			{/if}
		</SectionCard>
		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<StatCard label="Cells" value={fmtNum(summary?.cells ?? 0, 0)} />
			<StatCard
				label="Scored against benchmark"
				value={fmtNum(summary?.scored ?? 0, 0)}
				sub={summary?.benchmark_unavailable ? `${summary.benchmark_unavailable} missing a matching benchmark close` : ''}
			/>
			<StatCard
				label="Hit rate"
				value={summary?.hit_rate_pct === null || summary?.hit_rate_pct === undefined
					? '—'
					: `${fmtNum(summary.hit_rate_pct, 1)}%`}
				sub={summary?.directional ? `${summary.directional} directional cells` : 'no directional calls'}
			/>
			<StatCard
				label="Avg alpha"
				value={pct(summary?.avg_alpha_pct)}
				sub={summary?.median_alpha_pct === null || summary?.median_alpha_pct === undefined
					? ''
					: `median ${pct(summary.median_alpha_pct)}`}
			/>
		</div>

		<SectionCard title="Cells" description={`Run ${run.run_id} · ${run.status}`} flush overflow="visible">
			{#snippet actions()}
				{#if run.status === 'done' && hasPending}
					<Button size="sm" variant="outline" onclick={settlePending} disabled={settling || loadingRun}>
						{settling ? 'Checking cached bars…' : 'Settle pending outcomes'}
					</Button>
				{/if}
				<StatusBadge tone={running ? 'warn' : run.status === 'error' ? 'loss' : 'gain'}>
					{run.status}
				</StatusBadge>
			{/snippet}
			{#if settlement?.id === run.run_id}
				<p role="status" class="px-4 py-2 text-xs text-muted-foreground">
					{settlement.count ? `${settlement.count} ${settlement.count === 1 ? 'outcome' : 'outcomes'} settled.` : 'Pending outcomes are still waiting for completed cached bars.'}
				</p>
			{/if}
			{#if !run.cells?.length}
				<EmptyState title="No cells yet" description="The grid is queued or still starting." />
			{:else}
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Symbol</TableHead>
							<TableHead>Decision</TableHead>
							<TableHead>Stance</TableHead>
							<TableHead>Entry</TableHead>
							<TableHead class="text-right">Forward</TableHead>
							<TableHead class="text-right">Benchmark</TableHead>
							<TableHead class="text-right">Alpha</TableHead>
							<TableHead>Result</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each run.cells as cell (cell.seq)}
							<TableRow>
								<TableCell class="font-medium">{cell.symbol}</TableCell>
								<TableCell class="text-muted-foreground">{cell.decision_date}</TableCell>
								<TableCell>
									{#if cell.stance}
										<StatusBadge tone={stanceTone(cell.stance)}>{cell.stance}</StatusBadge>
									{:else}
										<span class="text-muted-foreground">—</span>
									{/if}
								</TableCell>
								<TableCell class="text-muted-foreground">{cell.entry_date ?? '—'}</TableCell>
								<TableCell class={`text-right tabular-nums ${toneFor(cell.forward_pct)}`}>
									{pct(cell.forward_pct)}
								</TableCell>
								<TableCell class={`text-right tabular-nums ${toneFor(cell.benchmark_pct)}`}>
									{pct(cell.benchmark_pct)}
								</TableCell>
								<TableCell class={`text-right tabular-nums ${toneFor(cell.alpha_pct)}`}>
									{pct(cell.alpha_pct)}
								</TableCell>
								<TableCell>
									<StatusBadge tone={cellTone(cell)}>{cellLabel(cell)}</StatusBadge>
									{#if cell.error}
										<span class="ml-2 text-[11px] text-muted-foreground">{cell.error}</span>
									{/if}
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			{/if}
		</SectionCard>

		{#if summary?.by_stance && Object.keys(summary.by_stance).length}
			<SectionCard title="By stance" description="Does the debate's confidence track its outcomes?">
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Stance</TableHead>
							<TableHead class="text-right">Cells</TableHead>
							<TableHead class="text-right">Hit rate</TableHead>
							<TableHead class="text-right">Avg alpha</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each Object.entries(summary.by_stance) as [stance, bucket] (stance)}
							<TableRow>
								<TableCell><StatusBadge tone={stanceTone(stance)}>{stance}</StatusBadge></TableCell>
								<TableCell class="text-right tabular-nums">{bucket.n}</TableCell>
								<TableCell class="text-right tabular-nums">
									{bucket.hit_rate_pct === null ? '—' : `${fmtNum(bucket.hit_rate_pct, 1)}%`}
								</TableCell>
								<TableCell class={`text-right tabular-nums ${toneFor(bucket.avg_alpha_pct)}`}>
									{pct(bucket.avg_alpha_pct)}
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</SectionCard>
		{/if}
	{/if}

	<SectionCard title={`Recent grids (${runs.length})`} flush>
		{#if !runs.length}
			<EmptyState title="No evaluation runs yet" description="Run a grid above to score the prompts." />
		{:else}
			<Table>
				<TableHeader>
					<TableRow>
						<TableHead>Run</TableHead>
						<TableHead>Symbols</TableHead>
						<TableHead>Window</TableHead>
						<TableHead class="text-right">Cells</TableHead>
						<TableHead class="text-right">Hit rate</TableHead>
						<TableHead class="text-right">Avg alpha</TableHead>
						<TableHead>Status</TableHead>
					</TableRow>
				</TableHeader>
				<TableBody>
					{#each runs as item (item.run_id)}
						<TableRow
							class="cursor-pointer"
							onclick={() => openRun(item.run_id)}
						>
							<TableCell><Button size="sm" variant="link" class="font-mono" onclick={(event) => { event.stopPropagation(); openRun(item.run_id); }}>{item.run_id}</Button></TableCell>
							<TableCell class="text-xs text-muted-foreground">
								{(item.config?.symbols || []).join(', ')}
							</TableCell>
							<TableCell class="text-xs text-muted-foreground">
								{item.config?.start} → {item.config?.end}
							</TableCell>
							<TableCell class="text-right tabular-nums">{item.summary?.cells ?? '—'}</TableCell>
							<TableCell class="text-right tabular-nums">
								{item.summary?.hit_rate_pct === null || item.summary?.hit_rate_pct === undefined
									? '—'
									: `${fmtNum(item.summary.hit_rate_pct, 1)}%`}
							</TableCell>
							<TableCell class={`text-right tabular-nums ${toneFor(item.summary?.avg_alpha_pct)}`}>
								{pct(item.summary?.avg_alpha_pct)}
							</TableCell>
							<TableCell>
								<StatusBadge tone={item.status === 'done' ? 'gain' : item.status === 'error' ? 'loss' : 'warn'}>
									{item.status}
								</StatusBadge>
							</TableCell>
						</TableRow>
					{/each}
				</TableBody>
			</Table>
		{/if}
	</SectionCard>
</div>
