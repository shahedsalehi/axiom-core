<script>
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	const STAGES = [
		{ key: 'backlog', label: 'Backlog' },
		{ key: 'researching', label: 'Researching' },
		{ key: 'backtested', label: 'Backtested' },
		{ key: 'planned', label: 'Planned' },
		{ key: 'executed', label: 'Executed' },
		{ key: 'closed', label: 'Closed' }
	];
	const STORE_KEY = 'axiom-ideas-stages';

	let cards = $state([]);
	let loaded = $state(false);
	let error = $state('');
	let dragId = $state(null);
	let overKey = $state('');

	const byStage = $derived.by(() => {
		const m = new Map(STAGES.map((s) => [s.key, []]));
		for (const c of cards) {
			const list = m.get(c.stage);
			if (list) list.push(c);
		}
		return m;
	});

	const summary = $derived(
		STAGES.map((s) => ({ key: s.key, label: s.label, count: (byStage.get(s.key) || []).length }))
	);

	const totalIdeas = $derived(cards.length);

	function defaultStage(p) {
		return p.latest_evaluation ? 'backtested' : 'backlog';
	}

	function loadStages() {
		try {
			const raw = localStorage.getItem(STORE_KEY);
			return raw ? JSON.parse(raw) : {};
		} catch {
			return {};
		}
	}

	function saveStages() {
		try {
			const map = {};
			for (const c of cards) map[c.id] = c.stage;
			localStorage.setItem(STORE_KEY, JSON.stringify(map));
		} catch {
			/* persistence is best-effort */
		}
	}

	onMount(async () => {
		const saved = loadStages();
		try {
			const r = await api.plans.list();
			const plans = r.plans || [];
			const details = await Promise.allSettled(plans.map((p) => api.plans.get(p.id)));
			const out = [];
			plans.forEach((p, i) => {
				const detail = details[i]?.status === 'fulfilled' ? details[i].value : null;
				const ideas = (detail && detail.trade_plan) || [];
				if (!ideas.length) return;
				const fallback = defaultStage(p);
				ideas.forEach((idea, idx) => {
					const id = `${p.id}:${idea.idea_id || idea.symbol || idx}`;
					out.push({
						id,
						planId: p.id,
						planTitle: p.title,
						kind: p.kind || 'manual',
						symbol: idea.symbol || p.symbol || '—',
						side: (idea.side || '').toLowerCase(),
						entry: idea.entry,
						stop: idea.stop,
						target: idea.target,
						instrument: idea.instrument || '',
						confidence: idea.confidence || '',
						date: p.date || '',
						stage: saved[id] || fallback
					});
				});
			});
			cards = out;
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	});

	function move(id, stageKey) {
		const c = cards.find((x) => x.id === id);
		if (!c || c.stage === stageKey) return;
		c.stage = stageKey;
		saveStages();
	}

	function onDragStart(e, id) {
		dragId = id;
		if (e.dataTransfer) e.dataTransfer.effectAllowed = 'move';
	}

	function onDragOver(e, stageKey) {
		e.preventDefault();
		if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
		overKey = stageKey;
	}

	function onDrop(e, stageKey) {
		e.preventDefault();
		if (dragId) {
			move(dragId, stageKey);
			dragId = null;
		}
		overKey = '';
	}

	/** Side is semantic: long is gain, short is loss, anything else is neutral. */
	function sideTone(side) {
		return side === 'long' ? 'gain' : side === 'short' ? 'loss' : 'muted';
	}

	function kindTone(kind) {
		return kind === 'morning' || kind === 'weekly' ? 'info' : 'muted';
	}

	function confTone(conf) {
		return conf === 'high' ? 'gain' : conf === 'medium' ? 'warn' : 'muted';
	}
</script>

<PageHeader
	title="Idea Pipeline"
	description="DealCloud-style kanban of trade ideas seeded from your research plans. Drag a card to change its stage — stages persist in this browser."
/>

<AsyncState loading={!loaded} {error} retry={() => location.reload()}>
	{#if !cards.length}
		<EmptyState
			title="No trade ideas yet"
			description="Run the Weekly or Morning Brief to seed the pipeline from a plan."
		/>
	{:else}
		<div class="space-y-6">
			<div class="grid gap-3 sm:grid-cols-4 lg:grid-cols-7">
				{#each summary as s (s.key)}
					<StatCard label={s.label} value={String(s.count)} />
				{/each}
				<StatCard label="Total ideas" value={String(totalIdeas)} />
			</div>

			<div class="grid gap-3 md:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-6">
				{#each STAGES as s (s.key)}
					<div
						class={cn(
							'flex flex-col rounded-lg border bg-card p-2.5 transition-colors',
							overKey === s.key ? 'border-primary bg-primary/5' : 'border-border'
						)}
						role="list"
						aria-label={`${s.label} stage`}
						ondragover={(e) => onDragOver(e, s.key)}
						ondrop={(e) => onDrop(e, s.key)}
					>
						<div class="mb-2.5 flex items-center justify-between gap-2">
							<span class="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
								{s.label}
							</span>
							<StatusBadge tone="muted">{(byStage.get(s.key) || []).length}</StatusBadge>
						</div>
						<div class="flex max-h-[70vh] min-h-16 flex-col gap-2 overflow-y-auto">
							{#each byStage.get(s.key) || [] as c (c.id)}
								<div
									class={cn(
										'cursor-pointer rounded-md border border-border border-l-2 border-l-primary bg-background px-3 py-2.5 text-left transition-all hover:-translate-y-px hover:shadow-md',
										dragId === c.id && 'opacity-45'
									)}
									role="button"
									tabindex="0"
									draggable="true"
									ondragstart={(e) => onDragStart(e, c.id)}
									ondragend={() => {
										dragId = null;
										overKey = '';
									}}
									onclick={() => goto(`/plans/${c.planId}`)}
									onkeydown={(e) => {
										if (e.key === 'Enter' || e.key === ' ') {
											e.preventDefault();
											goto(`/plans/${c.planId}`);
										}
									}}
									title="Open plan"
								>
									<div class="flex items-center justify-between gap-2">
										<span class="break-words text-[15px] font-semibold tracking-wide">{c.symbol}</span>
										<StatusBadge tone={sideTone(c.side)}>{c.side || '—'}</StatusBadge>
									</div>
									<div class="mt-1.5 flex flex-wrap gap-1">
										<StatusBadge tone={kindTone(c.kind)}>{c.kind}</StatusBadge>
										{#if c.instrument}<StatusBadge tone="muted">{c.instrument}</StatusBadge>{/if}
										{#if c.confidence}
											<StatusBadge tone={confTone(c.confidence)}>{c.confidence}</StatusBadge>
										{/if}
									</div>
									<div class="mt-2 flex flex-wrap gap-3.5">
										<div class="flex min-w-10 flex-col gap-px">
											<span class="text-[10px] uppercase tracking-wider text-muted-foreground">Entry</span>
											<span class="tnum text-xs font-semibold">{fmtNum(c.entry, 2)}</span>
										</div>
										<div class="flex min-w-10 flex-col gap-px">
											<span class="text-[10px] uppercase tracking-wider text-muted-foreground">Stop</span>
											<span class="tnum text-xs font-semibold">{fmtNum(c.stop, 2)}</span>
										</div>
										<div class="flex min-w-10 flex-col gap-px">
											<span class="text-[10px] uppercase tracking-wider text-muted-foreground">Target</span>
											<span class="tnum text-xs font-semibold">{fmtNum(c.target, 2)}</span>
										</div>
									</div>
									<div class="mt-2 flex items-center justify-between gap-2">
										<span class="tnum text-[11px] text-muted-foreground">{c.date || '—'}</span>
										<select
											class="h-6 cursor-pointer rounded-md border border-input bg-secondary px-1.5 text-[11px] text-foreground outline-none focus-visible:border-ring"
											value={c.stage}
											aria-label="Stage for {c.symbol}"
											onchange={(e) => move(c.id, e.currentTarget.value)}
											onclick={(e) => e.stopPropagation()}
										>
											{#each STAGES as st (st.key)}
												<option value={st.key}>{st.label}</option>
											{/each}
										</select>
									</div>
								</div>
							{/each}
						</div>
					</div>
				{/each}
			</div>
		</div>
	{/if}
</AsyncState>
