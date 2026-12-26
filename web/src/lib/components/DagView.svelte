<script>
	import Markdown from '$lib/components/Markdown.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';

	let { plan = null, run = null, editable = false, onSave = null, onChanged = null } = $props();

	const CHECKS = ['columns', 'date_monotonic', 'no_lookahead', 'value_bounds'];

	let editId = $state(null);
	let editArgs = $state('');
	let editChecks = $state([]);
	let editError = $state('');
	let saving = $state(false);
	let openTasks = $state({});

	function tasks() {
		return plan?.plan?.tasks || [];
	}

	function layers() {
		if (plan?.layers?.length) return plan.layers;
		const ts = tasks().map((t) => t.id);
		return ts.length ? [ts] : [];
	}

	function artifactFor(id) {
		return run?.artifacts?.[id] || null;
	}

	function statusOf(id) {
		const a = artifactFor(id);
		if (!a) return run ? 'pending' : 'draft';
		if (a.status === 'ok') return (a.retries || 0) > 0 ? 'retry' : 'ok';
		return a.status; // ok | fail | cached
	}

	/** Task / plan state → semantic StatusBadge tone (green means done, not "nice"). */
	function statusTone(s) {
		if (s === 'ok' || s === 'cached' || s === 'approved') return 'gain';
		if (s === 'fail' || s === 'failed') return 'loss';
		if (s === 'retry' || s === 'running') return 'info';
		return 'muted';
	}

	function consumesOf(t) {
		return t?.consumes?.length ? t.consumes.join(', ') : '—';
	}

	function toggle(id) {
		openTasks = { ...openTasks, [id]: !openTasks[id] };
	}

	function startEdit(t) {
		editId = t.id;
		editArgs = JSON.stringify(t.tool_args || {}, null, 2);
		editChecks = [...(t.checks || [])];
		editError = '';
	}

	function toggleCheck(c) {
		editChecks = editChecks.includes(c) ? editChecks.filter((x) => x !== c) : [...editChecks, c];
	}

	async function saveEdit() {
		editError = '';
		let args;
		try {
			args = JSON.parse(editArgs || '{}');
		} catch (e) {
			editError = 'tool_args is not valid JSON: ' + e.message;
			return;
		}
		const next = tasks().map((t) => (t.id === editId ? { ...t, tool_args: args, checks: editChecks } : t));
		saving = true;
		try {
			await onSave(next);
			editId = null;
			onChanged?.();
		} catch (e) {
			editError = e.message;
		} finally {
			saving = false;
		}
	}

	function metricsText(a) {
		if (!a?.summary) return 'no result yet';
		try {
			const o = JSON.parse(a.summary);
			const keep = ['return_pct', 'sharpe', 'max_drawdown_pct', 'oos_return_pct', 'oos_sharpe', 'symbol', 'strategy'];
			const parts = keep.filter((k) => o[k] !== undefined).map((k) => `${k}=${o[k]}`);
			const s = parts.join(', ') || a.summary.slice(0, 160);
			return s.length > 220 ? s.slice(0, 220) + '…' : s;
		} catch {
			const s = String(a.summary);
			return s.length > 220 ? s.slice(0, 220) + '…' : s;
		}
	}
</script>

{#if !plan}
	<EmptyState
		title="No plan compiled yet"
		description="Build a brief above and compile it to get a task DAG."
	/>
{:else}
	<div class="space-y-3">
		<div class="flex flex-wrap items-center gap-2">
			<h3 class="text-sm font-semibold">{plan.title || 'DAG plan'}</h3>
			<StatusBadge tone={statusTone(plan.status)}>{plan.status || 'draft'}</StatusBadge>
		</div>
		{#if plan.meta?.fallback}
			<p class="text-xs text-muted-foreground">
				Template chain (planner LLM unavailable — deterministic fallback).
			</p>
		{/if}
		{#each layers() as layer, li}
			<div class="text-[11px] font-medium tracking-wider text-muted-foreground uppercase">
				layer {li + 1}
			</div>
			<div class="flex flex-wrap items-stretch gap-2">
				{#each layer as tid, ti}
					{@const t = tasks().find((x) => x.id === tid)}
					{#if ti > 0}<span class="self-center text-muted-foreground">→</span>{/if}
					<div class="min-w-[200px] flex-1 basis-[200px] rounded-lg border bg-card p-2.5">
						<div class="flex items-center justify-between gap-2">
							<code class="font-mono text-xs">{tid}</code>
							<StatusBadge tone={statusTone(statusOf(tid))}>{statusOf(tid)}</StatusBadge>
						</div>
						<div class="mt-1 text-xs text-muted-foreground">{t?.tool || '?'} · needs {consumesOf(t)}</div>
						<div class="text-xs">{metricsText(artifactFor(tid))}</div>
						{#if artifactFor(tid)?.errors?.length}
							<div class="text-xs text-loss">{artifactFor(tid).errors[0]}</div>
						{/if}
						<div class="mt-2 flex flex-wrap gap-2">
							<Button variant="outline" size="xs" onclick={() => toggle(tid)}>
								{openTasks[tid] ? 'hide' : 'details'}
							</Button>
							{#if editable && plan.status === 'draft' && t}
								<Button variant="ghost" size="xs" onclick={() => startEdit(t)}>edit</Button>
							{/if}
						</div>
						{#if openTasks[tid] && t}
							<div class="mt-2 text-xs">
								<div class="text-muted-foreground">args</div>
								<pre
									class="mt-1 overflow-auto rounded-md bg-muted p-2 font-mono text-[11px] whitespace-pre-wrap break-words">{JSON.stringify(
										t.tool_args || {},
										null,
										1
									)}</pre>
								<div class="mt-1 text-muted-foreground">checks: {(t.checks || []).join(', ') || '—'}</div>
								<div class="text-muted-foreground">
									produces: {(t.produces?.columns || []).map((c) => c.name).join(', ') || '—'}
								</div>
							</div>
						{/if}
						{#if editId === tid}
							<div class="mt-2 border-t border-dashed pt-2">
								<Label for="dag-args-{tid}" class="mb-1 text-xs text-muted-foreground">
									tool_args (JSON)
								</Label>
								<Textarea id="dag-args-{tid}" rows={5} bind:value={editArgs} class="font-mono text-xs" />
								<div class="mt-2 text-xs text-muted-foreground">checks</div>
								<div class="mt-1 flex flex-wrap gap-2.5">
									{#each CHECKS as c}
										<div class="flex items-center gap-1.5">
											<Checkbox
												id="dag-check-{tid}-{c}"
												checked={editChecks.includes(c)}
												onCheckedChange={() => toggleCheck(c)}
											/>
											<Label for="dag-check-{tid}-{c}" class="text-xs font-normal">{c}</Label>
										</div>
									{/each}
								</div>
								{#if editError}<div class="mt-1 text-xs text-loss">{editError}</div>{/if}
								<div class="mt-2 flex flex-wrap gap-2">
									<Button size="xs" onclick={saveEdit} disabled={saving}>
										{saving ? 'saving…' : 'save'}
									</Button>
									<Button variant="outline" size="xs" onclick={() => (editId = null)}>cancel</Button>
								</div>
							</div>
						{/if}
					</div>
				{/each}
			</div>
		{/each}

		{#if run}
			<div class="mt-3 grid gap-3 sm:grid-cols-3">
				<div class="rounded-lg border bg-card p-4">
					<div class="text-[11px] font-medium tracking-wider text-muted-foreground uppercase">run</div>
					<div class="mt-1 truncate font-mono text-sm" title={run.run_id}>{run.run_id}</div>
					<div class="mt-1 text-xs text-muted-foreground">{run.status}</div>
				</div>
				<StatCard
					label="tasks ok"
					value={Object.values(run.artifacts || {}).filter((a) => a.status === 'ok' || a.status === 'cached').length}
					sub="of {Object.keys(run.artifacts || {}).length}"
				/>
				<StatCard
					label="evidence coverage"
					value={`${run.coverage?.coverage_pct ?? '—'}${run.coverage ? '%' : ''}`}
					sub="{run.coverage?.n_covered ?? 0}/{run.coverage?.n_ideas ?? 0} ideas backed by taskIds"
				/>
			</div>
			{#if run.report}
				<div class="rounded-lg border bg-card p-4">
					<h3 class="mb-2 text-sm font-semibold">Investigation + trade plan</h3>
					<Markdown content={run.report} />
				</div>
			{/if}
		{/if}
	</div>
{/if}
