<script>
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import Markdown from '$lib/components/Markdown.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	const title = 'Economy Reports';
	const sub =
		'Every investigative report the simulator has written, newest first. Each one records the prompt version, the model, and the tool calls behind it, so a conclusion can be traced back to the scenario that produced it.';

	// Economy reports are agent sessions of kind "economy", so they live in the same store as
	// research sessions and appear on the Research page too. This page is the focused view.
	let reports = $state([]);
	let loading = $state(true);
	let error = $state('');
	let selected = $state(null);
	let detail = $state(null);
	let detailLoading = $state(false);
	let detailError = $state('');

	const KIND = 'economy';

	async function load() {
		error = '';
		loading = true;
		try {
			const res = await api.agent.sessions();
			reports = (res.sessions || []).filter((s) => s.kind === KIND);
		} catch (e) {
			error = e.message || 'Could not load the reports.';
			reports = [];
		} finally {
			loading = false;
		}
		if (reports.length) open(reports[0].id);
	}

	async function open(id) {
		selected = id;
		detail = null;
		detailError = '';
		detailLoading = true;
		try {
			detail = await api.agent.get(id);
		} catch (e) {
			detailError = e.message || 'Could not open that report.';
		} finally {
			detailLoading = false;
		}
	}

	async function remove(id) {
		try {
			await api.agent.del(id);
			reports = reports.filter((r) => r.id !== id);
			if (selected === id) {
				selected = null;
				detail = null;
				if (reports.length) open(reports[0].id);
			}
		} catch (e) {
			detailError = e.message || 'Could not delete that report.';
		}
	}

	function fmtTime(ts) {
		if (!ts) return '—';
		const d = new Date(Number(ts) * 1000);
		if (Number.isNaN(d.getTime())) return '—';
		return d.toLocaleString(undefined, {
			year: 'numeric',
			month: 'short',
			day: '2-digit',
			hour: '2-digit',
			minute: '2-digit'
		});
	}

	function relative(ts) {
		if (!ts) return '';
		const secs = Date.now() / 1000 - Number(ts);
		if (secs < 60) return 'just now';
		if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
		if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
		return `${Math.floor(secs / 86400)}d ago`;
	}

	function toolEvents(session) {
		return (session?.events || []).filter((e) => e.type === 'tool');
	}

	const econ = $derived(detail?.econ || null);

	load();
</script>

<PageHeader {title} description={sub}>
	{#snippet actions()}
		<Button variant="outline" onclick={() => goto('/economy')}>Back to the simulator</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	<AsyncState loading={loading} error={error} retry={load} emptyWhen={!reports.length}>
		{#snippet empty()}
			<EmptyState
				title="No economy reports yet"
				description="Run one from the Economy Simulator page — the model investigates with the simulator's own tools and files the result here."
			/>
		{/snippet}

		<SectionCard
			title="All reports"
			description="Click a row to read it. Reports are ordered newest first."
			flush
		>
			<div class="overflow-x-auto">
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Report</TableHead>
							<TableHead>Run</TableHead>
							<TableHead class="text-right">Tool calls</TableHead>
							<TableHead class="text-right">Status</TableHead>
							<TableHead />
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each reports as r (r.id)}
							<TableRow class={selected === r.id ? 'bg-muted/50' : ''}>
								<TableCell>
									<button
										type="button"
										class="text-left font-medium outline-none hover:underline focus-visible:ring-3 focus-visible:ring-ring/50"
										onclick={() => open(r.id)}
									>
										{r.title}
									</button>
									<div class="text-xs text-muted-foreground">{r.objective || ''}</div>
								</TableCell>
								<TableCell class="whitespace-nowrap text-xs">
									<div>{fmtTime(r.created_at)}</div>
									<div class="text-muted-foreground">{relative(r.created_at)}</div>
								</TableCell>
								<TableCell class="text-right">{r.runs}</TableCell>
								<TableCell class="text-right">
									<StatusBadge tone={r.status === 'complete' ? 'gain' : 'muted'}>
										{r.status}
									</StatusBadge>
								</TableCell>
								<TableCell class="text-right">
									<Button variant="outline" size="sm" onclick={() => remove(r.id)}>Delete</Button>
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</div>
		</SectionCard>

		{#if selected}
			<AsyncState loading={detailLoading} error={detailError} retry={() => open(selected)} emptyWhen={!detail}>
				{#snippet empty()}
					<EmptyState title="Nothing to show" description="That report could not be read." />
				{/snippet}

				{#if detail}
					<SectionCard
						title={detail.title}
						description={`${fmtTime(detail.created_at)} · ${relative(detail.created_at)}`}
					>
						<div class="mb-4 flex flex-wrap items-center gap-2">
							{#if econ?.prompt_id}
								<StatusBadge tone="muted">{econ.prompt_id} v{econ.prompt_version}</StatusBadge>
							{/if}
							{#if econ?.model}
								<StatusBadge tone="muted">{econ.model}</StatusBadge>
							{/if}
							{#if econ?.tool_calls != null}
								<StatusBadge tone="muted">{econ.tool_calls} tool calls</StatusBadge>
							{/if}
							<StatusBadge tone="info">simulated — not observed data</StatusBadge>
						</div>

						<div class="max-w-[78ch]">
							<Markdown content={detail.report || '_No report text was stored._'} />
						</div>

						{#if toolEvents(detail).length}
							<div class="mt-6">
								<h4 class="mb-2 text-sm font-medium">Working — the tool calls behind this report</h4>
								<ol class="space-y-1 text-sm">
									{#each toolEvents(detail) as e, i (i)}
										<li class="flex gap-3 border-b border-border py-1.5">
											<span class="w-6 shrink-0 text-right text-xs text-muted-foreground">{i + 1}</span>
											<span>{e.message}</span>
										</li>
									{/each}
								</ol>
							</div>
						{/if}
					</SectionCard>
				{/if}
			</AsyncState>
		{/if}
	</AsyncState>
</div>
