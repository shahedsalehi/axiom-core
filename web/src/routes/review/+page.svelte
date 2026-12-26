<script>
	/**
	 * Review — the Friday scorecard, computed rather than written (review #2 Q4-3).
	 *
	 * The numbers on this page come from the ledger, the NAV history, the order intents and the
	 * shadow ideas. The markdown body is the same one a notification can carry; the tables above it
	 * exist so a reader does not have to parse prose to see what the week did.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import Markdown from '$lib/components/Markdown.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { toast } from 'svelte-sonner';
	import { fmtNum } from '$lib/format';

	let review = $state(null);
	let shadows = $state(null);
	let loading = $state(true);
	let busy = $state(false);
	let error = $state('');
	let flowDate = $state('');
	let householdFlow = $state(undefined);
	let activeFlow = $state(undefined);
	let flowReference = $state('');

	async function load() {
		loading = true;
		error = '';
		try {
			review = await api.weeklyReview();
			shadows = await api.portfolioShadows();
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	async function evaluateShadows() {
		busy = true;
		try {
			await api.evaluateShadows({ limit: 100 });
			shadows = await api.portfolioShadows();
			review = await api.weeklyReview();
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function saveFlows(event) {
		event.preventDefault();
		busy = true;
		try {
			await api.recordNavCashFlows(flowDate, {
				household_flow: householdFlow,
				active_flow: activeFlow,
				reference: flowReference.trim()
			});
			toast.success('Reconciled cash flows saved');
			await load();
		} catch (e) {
			toast.error(e.message);
		} finally {
			busy = false;
		}
	}

	onMount(load);

	const week = $derived(review?.sections?.week ?? {});
	const shadowsSummary = $derived(shadows?.summary ?? {});
</script>

<PageHeader
	title="Review"
	description="What the week actually did: trades against the budget, R by bucket and setup, the scoreboard, and the ideas you did not take. Every number here is computed from the ledger."
>
	{#snippet actions()}
		<Button variant="outline" size="sm" onclick={load} disabled={loading || busy}>
			{loading ? 'Loading…' : 'Refresh'}
		</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</div>
	{/if}

	<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
		<StatCard
			label="Trades this week"
			value={fmtNum(week.trades ?? 0, 0)}
			detail={`budget ${week.budget ?? '?'}`}
		/>
		<StatCard
			label="Average R"
			value={week.avg_r == null ? '—' : `${week.avg_r > 0 ? '+' : ''}${fmtNum(week.avg_r, 2)}R`}
			detail={week.n ? `${week.wins}/${week.n} winners` : 'no closed trades'}
		/>
		<StatCard
			label="Shadows"
			value={fmtNum(shadowsSummary.evaluated ?? 0, 0)}
			detail={`of ${fmtNum(shadowsSummary.n ?? 0, 0)} proposed and skipped`}
		/>
		<StatCard
			label="Order refusals"
			value={
				review?.sections?.orders?.refusal_rate == null
					? '—'
					: `${fmtNum((review.sections.orders.refusal_rate ?? 0) * 100, 0)}%`
			}
			detail={`${review?.sections?.orders?.sent ?? 0} sent`}
		/>
	</div>

	<SectionCard title="Reconcile cash flows" description="Enter signed net flows in USD for the interval ending on an existing NAV snapshot. Enter zero for a verified interval with no flow.">
		<form class="grid gap-3 sm:grid-cols-2" onsubmit={saveFlows}>
			<div><Label for="flow-date">Snapshot date</Label><Input id="flow-date" type="date" bind:value={flowDate} required /></div>
			<div><Label for="flow-household">Household net deposits and withdrawals</Label><Input id="flow-household" type="number" step="any" bind:value={householdFlow} required /></div>
			<div><Label for="flow-active">Net transfers to or from the active sleeve</Label><Input id="flow-active" type="number" step="any" bind:value={activeFlow} required /></div>
			<div><Label for="flow-reference">Reconciliation reference</Label><Input id="flow-reference" bind:value={flowReference} required maxlength={500} /></div>
			<Button class="justify-self-start" type="submit" disabled={busy}>Save reconciled flows</Button>
		</form>
	</SectionCard>

	<SectionCard
		title="The review"
		description="Same content a Telegram digest can carry; the numbers are the source, not the prose."
	>
		{#snippet actions()}
			<StatusBadge tone={week.over_budget ? 'warn' : 'info'}>
				{week.over_budget ? 'over budget' : 'within budget'}
			</StatusBadge>
		{/snippet}
		{#if loading}
			<p class="py-4 text-sm text-muted-foreground">Loading the review…</p>
		{:else if review}
			<Markdown content={review.markdown} className="max-w-[78ch]" />
		{:else}
			<EmptyState title="No review yet" description="A review appears once the ledger has a week to report." />
		{/if}
	</SectionCard>

	<SectionCard
		title="Shadow ideas"
		description="Every idea the desk proposed that was not taken. Marked against real bars with the OMS's own stop, target and horizon."
	>
		{#snippet actions()}
			<Button variant="outline" size="sm" onclick={evaluateShadows} disabled={busy || loading}>
				{busy ? 'Evaluating…' : 'Evaluate'}
			</Button>
		{/snippet}
		{#if shadows?.items?.length}
			<div class="divide-y">
				{#each shadows.items as idea (idea.id)}
					<div class="flex flex-wrap items-baseline gap-2 py-2 text-sm">
						<span class="w-16 font-medium">{idea.symbol}</span>
						<StatusBadge tone={idea.status === 'evaluated' ? 'info' : 'warn'}>{idea.status}</StatusBadge>
						<span class="text-xs text-muted-foreground">{idea.reason || 'not executed'}</span>
						<span class="ml-auto text-xs tabular-nums">
							{idea.outcome_r == null ? '—' : `${idea.outcome_r > 0 ? '+' : ''}${fmtNum(idea.outcome_r, 2)}R`}
						</span>
					</div>
				{/each}
			</div>
		{:else}
			<EmptyState
				title="Nothing skipped"
				description="Shadows appear when the desk proposes an idea that post-processing, the policy or you refuse."
			/>
		{/if}
	</SectionCard>
</div>
