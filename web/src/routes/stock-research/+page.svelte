<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import { toast } from 'svelte-sonner';

	/**
	 * Stock Research — the one-symbol/one-event counterpart to Plans.
	 *
	 * Each report is a `kind="stock"` agent session: it pre-fetches the quote, today's
	 * technicals (with the labelled partial bar), company news and earnings, runs the
	 * news + backtest + walk-forward + event-study protocol, and can publish a 0-1 idea
	 * plan. The full report lives on /research?session=<id>; this page is the log.
	 */

	const QUESTION_PRESETS = [
		'Is it a buy right now?',
		'Why did it move today?',
		'Earnings setup & risk/reward',
		'Technical trend & key levels'
	];

	let sessions = $state([]);
	let loaded = $state(false);
	let error = $state('');
	let info = $state('');
	let busy = $state(false);
	let symbol = $state('');
	let question = $state('');

	const stockSessions = $derived(sessions.filter((s) => s.kind === 'stock'));
	const hasActiveRuns = $derived(
		stockSessions.some((s) => s.status === 'running' || s.status === 'queued')
	);
	const canStart = $derived(!busy && symbol.trim().length > 0);

	onMount(() => {
		symbol = new URLSearchParams(window.location.search).get('symbol')?.trim().toUpperCase() || '';
		load();
	});

	$effect(() => {
		if (!hasActiveRuns) return;
		const timer = setInterval(() => {
			load({ silent: true });
		}, 4000);
		return () => clearInterval(timer);
	});

	async function load({ silent = false } = {}) {
		if (!silent) error = '';
		try {
			const res = await api.agent.sessions();
			sessions = res.sessions || [];
		} catch (e) {
			if (!silent) error = e.message || 'could not load stock research';
		} finally {
			loaded = true;
		}
	}

	async function start() {
		if (!canStart) return;
		error = '';
		info = '';
		busy = true;
		try {
			const res = await api.agent.stockResearch({
				symbol: symbol.trim().toUpperCase(),
				question: question.trim() || undefined
			});
			info = `Started ${res.title || 'stock research'} — it runs in the background and will publish a plan if the evidence supports one.`;
			toast.success('Stock research started');
			symbol = '';
			question = '';
			await load();
		} catch (e) {
			error = e.message || 'could not start the stock research';
			toast.error(error);
		} finally {
			busy = false;
		}
	}

	function tone(status) {
		if (status === 'done') return 'gain';
		if (status === 'error') return 'loss';
		if (status === 'running' || status === 'queued') return 'warn';
		return 'muted';
	}

	function when(ts) {
		const n = Number(ts);
		return Number.isFinite(n) && n > 0 ? new Date(n * 1000).toLocaleString() : '—';
	}

	function firstSymbol(s) {
		if (Array.isArray(s?.symbols) && s.symbols.length > 0) {
			return String(s.symbols[0] || '').trim().toUpperCase();
		}
		return '';
	}
</script>

<PageHeader
	title="Stock Research"
	description="One stock or market event, researched to an evidence trail: news, tape, backtest, walk-forward, event study, and a 0-1 idea plan. Every report is a session on the Research page; plans publish to Plans."
/>

<div class="space-y-4">
	{#if error}
		<div class="rounded-md border border-loss/40 bg-loss/10 px-3.5 py-2.5 text-sm">{error}</div>
	{/if}
	{#if info}
		<div class="rounded-md border border-gain/40 bg-gain/10 px-3.5 py-2.5 text-sm">{info}</div>
	{/if}

	<SectionCard
		title="Research a stock or event"
		description="The ticker is required. The question focuses the news search and the verdict; leave it blank for a full news + tape + validation review."
	>
		<form
			class="grid gap-3 sm:grid-cols-[minmax(8rem,12rem)_1fr_auto] sm:items-end"
			onsubmit={(e) => {
				e.preventDefault();
				start();
			}}
		>
			<div class="flex flex-col gap-1">
				<Label for="stock-symbol" class="text-[10px] font-semibold tracking-wider uppercase"
					>Symbol</Label
				>
				<Input
					id="stock-symbol"
					bind:value={symbol}
					placeholder="GOOGL"
					autocomplete="off"
					class="tnum h-9 uppercase"
				/>
			</div>
			<div class="flex flex-col gap-1">
				<Label for="stock-question" class="text-[10px] font-semibold tracking-wider uppercase"
					>Question (optional)</Label
				>
				<Textarea
					id="stock-question"
					bind:value={question}
					rows={2}
					placeholder="Why did it fall today, and is it a good swing buy now?"
					class="min-h-9 resize-y"
				/>
			</div>
			<Button type="submit" disabled={!canStart} class="h-9">
				{busy ? 'Starting…' : 'Start research'}
			</Button>
		</form>
		<div class="mt-2.5 flex flex-wrap items-center gap-1.5">
			<span class="text-[11px] text-muted-foreground">Quick prompts:</span>
			{#each QUESTION_PRESETS as preset (preset)}
				<button
					type="button"
					class="rounded-full border border-border bg-muted/40 px-2.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:border-primary/50 hover:bg-accent hover:text-foreground"
					onclick={() => {
						question = preset;
					}}
				>
					{preset}
				</button>
			{/each}
		</div>
		<p class="mt-2 text-xs text-muted-foreground">
			A daily backtest uses completed bars through the last close; today's live move is included
			in the technicals as a labelled partial bar, and the event study compares it with historical
			gaps. The report says which is which.
		</p>
	</SectionCard>

	<SectionCard
		title="Stock research log"
		description={hasActiveRuns
			? 'Newest first — auto-refreshing while a report runs.'
			: 'Newest first. Open a report for the evidence trail and the sources.'}
		flush
	>
		{#if !loaded}
			<div class="px-4 py-8 text-sm text-muted-foreground" aria-busy="true">Loading…</div>
		{:else if stockSessions.length === 0}
			<div class="px-4 py-6">
				<EmptyState
					title="No stock research yet"
					description="Start with a ticker and a question. The report will appear here and on the Research page."
				/>
			</div>
		{:else}
			<div class="divide-y divide-border">
				{#each stockSessions as s (s.id)}
					{@const sym = firstSymbol(s)}
					<div class="flex flex-wrap items-start justify-between gap-3 px-4 py-3">
						<div class="min-w-0 flex-1">
							<div class="flex flex-wrap items-center gap-2">
								<a
									href={`/research?session=${encodeURIComponent(s.id)}`}
									class="truncate text-sm font-semibold hover:text-primary hover:underline"
								>
									{s.title || s.id}
								</a>
								<StatusBadge tone={tone(s.status)}>{s.status}</StatusBadge>
								{#if s.plan_id}
									<a
										href={`/plans/${encodeURIComponent(s.plan_id)}`}
										class="text-xs text-primary hover:underline">plan →</a
									>
								{/if}
							</div>
							{#if s.objective}
								<p class="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{s.objective}</p>
							{/if}
							<p class="mt-1 text-[11px] text-muted-foreground">
								{when(s.updated_at || s.created_at)} · {s.provider || 'agent'}
							</p>
						</div>
						<div class="flex flex-wrap items-center gap-2">
							{#if sym}
								<Button
									size="sm"
									variant="outline"
									href={`/dive/${encodeURIComponent(sym)}`}
								>
									Deep dive
								</Button>
							{/if}
							<Button
								size="sm"
								variant="secondary"
								href={`/research?session=${encodeURIComponent(s.id)}`}
							>
								Open report →
							</Button>
						</div>
					</div>
				{/each}
			</div>
		{/if}
	</SectionCard>
</div>
