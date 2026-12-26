<script>
	import { onMount, onDestroy } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import DagView from '$lib/components/DagView.svelte';

	// brief builder (same fields as the research page)
	let title = $state('SPY momentum check');
	let objective = $state('Validate sma_cross on SPY: baseline, sweep, walk-forward robustness.');
	let symbolsText = $state('SPY');
	let strategiesText = $state('sma_cross');
	let contextText = $state('');
	let oneLiner = $state('');
	let parsing = $state(false);

	let plan = $state(null);
	let run = $state(null);
	let runId = $state(null);
	let error = $state('');
	let info = $state('');
	let busy = $state('');
	let disabled = $state(false);
	// interval id only — never rendered, so not reactive state
	let poller = null;

	function splitList(s) {
		return (s || '').split(/[,\s]+/).map((x) => x.trim()).filter(Boolean);
	}

	async function parseBrief() {
		error = '';
		if (!oneLiner.trim()) return;
		parsing = true;
		try {
			const b = await api.agent.parseBrief({ text: oneLiner });
			title = b.title || title;
			objective = b.objective || objective;
			if ((b.symbols || []).length) symbolsText = b.symbols.join(', ');
			if ((b.strategies || []).length) strategiesText = b.strategies.join(', ');
			if (b.context) contextText = b.context;
			info = 'Brief parsed from the one-liner.';
			toast.success(info);
		} catch (e) {
			error = e.message;
		} finally {
			parsing = false;
		}
	}

	function flagOff(e) {
		return e && /501|disabled/i.test(e.message || '');
	}

	async function compilePlan() {
		error = '';
		info = '';
		busy = 'compile';
		stopPoll();
		run = null;
		runId = null;
		try {
			plan = await api.agent.dag.plan({
				title,
				objective,
				symbols: splitList(symbolsText),
				strategies: splitList(strategiesText),
				context: contextText
			});
			info = `Plan compiled: ${plan.plan.tasks.length} tasks in ${plan.layers?.length || '?'} layers. Review, edit, then approve.`;
			toast.success(info);
		} catch (e) {
			if (flagOff(e)) {
				disabled = true;
				error = 'DAG executor is disabled on this server (AXIOM_DAG_ENABLED=0).';
			} else error = e.message;
		} finally {
			busy = '';
		}
	}

	async function refreshPlan() {
		if (!plan) return;
		plan = await api.agent.dag.get(plan.plan_id);
	}

	async function saveTasks(nextTasks) {
		plan = await api.agent.dag.update(plan.plan_id, { tasks: nextTasks });
		info = 'Plan updated and revalidated.';
		toast.success(info);
	}

	async function approve() {
		error = '';
		busy = 'approve';
		try {
			await api.agent.dag.approve(plan.plan_id);
			await refreshPlan();
			info = 'Plan approved — ready to run.';
			toast.success(info);
		} catch (e) {
			error = e.message;
		} finally {
			busy = '';
		}
	}

	async function startRun() {
		error = '';
		busy = 'run';
		try {
			const r = await api.agent.dag.run(plan.plan_id);
			runId = r.run_id;
			info = `Run ${runId} started — polling per-layer progress…`;
			toast.info(info);
			startPoll();
		} catch (e) {
			error = e.message;
		} finally {
			busy = '';
		}
	}

	function startPoll() {
		stopPoll();
		poller = setInterval(pollRun, 2000);
		pollRun();
	}

	function stopPoll() {
		if (poller) clearInterval(poller);
		poller = null;
	}

	async function pollRun() {
		if (!runId) return;
		try {
			run = await api.agent.dag.runStatus(runId);
			if (run.status === 'done' || run.status === 'partial' || run.status === 'error') {
				stopPoll();
				info = run.status === 'done' ? `Run ${runId} done.` : `Run ${runId} ${run.status} — siblings preserved, see per-task badges.`;
				if (run.status === 'done') toast.success(info);
				else if (run.status === 'partial') toast.warning(info);
				else toast.error(info);
			}
		} catch (e) {
			if (!flagOff(e)) error = e.message;
			stopPoll();
		}
	}

	function statusTone(s) {
		if (s === 'done' || s === 'approved') return 'gain';
		if (s === 'error') return 'loss';
		if (s === 'partial' || s === 'running') return 'warn';
		return 'muted';
	}

	onMount(() => {});
	onDestroy(stopPoll);
</script>

<PageHeader
	title="Plan-as-Contract DAG"
	description="Compile a brief into an explicit tool-task contract, review the DAG, approve, then run it layer by layer. Every number in the synthesis cites the taskId that computed it."
/>

{#if disabled}
	<SectionCard title="DAG executor disabled">
		<p class="text-sm text-muted-foreground">
			DAG executor is disabled on this server (<code class="rounded bg-muted px-1 py-0.5 text-xs">AXIOM_DAG_ENABLED=0</code>).
			Set it to <code class="rounded bg-muted px-1 py-0.5 text-xs">1</code> and restart the backend to use this page.
		</p>
	</SectionCard>
{:else}
	<div class="space-y-6">
		<SectionCard title="1 · Brief">
			<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
				<div class="grid gap-1.5 sm:col-span-2 lg:col-span-3">
					<Label for="dag-oneliner">One-liner</Label>
					<div class="flex gap-2">
						<Input
							id="dag-oneliner"
							bind:value={oneLiner}
							placeholder="e.g. check sma_cross on SPY and QQQ"
						/>
						<Button
							variant="outline"
							size="sm"
							class="shrink-0"
							onclick={parseBrief}
							disabled={parsing || !oneLiner.trim()}
						>
							{parsing ? 'parsing…' : 'parse'}
						</Button>
					</div>
				</div>
				<div class="grid gap-1.5">
					<Label for="dag-title">Title</Label>
					<Input id="dag-title" bind:value={title} />
				</div>
				<div class="grid gap-1.5 sm:col-span-2">
					<Label for="dag-objective">Objective</Label>
					<Input id="dag-objective" bind:value={objective} />
				</div>
				<div class="grid gap-1.5">
					<Label for="dag-symbols">Symbols</Label>
					<Input id="dag-symbols" bind:value={symbolsText} placeholder="SPY, QQQ" />
				</div>
				<div class="grid gap-1.5">
					<Label for="dag-strategies">Strategies</Label>
					<Input id="dag-strategies" bind:value={strategiesText} placeholder="sma_cross, rsi" />
				</div>
				<div class="grid gap-1.5">
					<Label for="dag-context">Context</Label>
					<Input id="dag-context" bind:value={contextText} placeholder="timeframe, constraints…" />
				</div>
			</div>
			<div class="mt-4">
				<Button onclick={compilePlan} disabled={busy === 'compile'}>
					{busy === 'compile' ? 'compiling…' : 'compile plan'}
				</Button>
			</div>
		</SectionCard>

		{#if error}
			<div class="rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
				{error}
			</div>
		{/if}
		{#if info}
			<p class="text-sm text-muted-foreground">{info}</p>
		{/if}

		{#if plan}
			<SectionCard title="2 · Review &amp; approve">
				<div class="flex flex-wrap items-center gap-3">
					<StatusBadge tone={statusTone(plan.status)}>plan {plan.status}</StatusBadge>
					<Button
						onclick={approve}
						disabled={busy === 'approve' || plan.status === 'approved'}
					>
						{plan.status === 'approved' ? 'approved ✓' : busy === 'approve' ? 'approving…' : 'approve plan'}
					</Button>
					<Button
						variant="outline"
						onclick={startRun}
						disabled={busy === 'run' || plan.status !== 'approved'}
					>
						{busy === 'run' ? 'starting…' : 'run plan'}
					</Button>
					<Button variant="ghost" onclick={refreshPlan}>refresh</Button>
					{#if runId}
						<span class="text-xs text-muted-foreground">run {runId}</span>
					{/if}
				</div>
			</SectionCard>

			<SectionCard title="3 · DAG">
				{#snippet actions()}
					{#if run?.status}
						<StatusBadge tone={statusTone(run.status)}>run {run.status}</StatusBadge>
					{/if}
				{/snippet}
				<DagView {plan} {run} editable={true} onSave={saveTasks} onChanged={refreshPlan} />
			</SectionCard>
		{/if}
	</div>
{/if}

