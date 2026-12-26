<script>
	import { onMount, tick } from 'svelte';
	import { page } from '$app/state';
	import { afterNavigate } from '$app/navigation';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { cn } from '$lib/utils.js';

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
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';

	const STATUSES = ['watch', 'research', 'active', 'dropped'];
	const STATUS_LABELS = { watch: 'Watch', research: 'Research', active: 'Active', dropped: 'Dropped' };

	let memos = $state([]);
	let health = $state(null);
	let selectedId = $state(null);
	let selected = $state(null);
	let loaded = $state(false);
	let saving = $state(false);
	let error = $state('');
	let evidenceDraft = $state('');

	const statusTone = (s) =>
		s === 'active' ? 'gain' : s === 'research' ? 'info' : s === 'dropped' ? 'loss' : 'muted';

	const staleIds = $derived(new Set((health?.stale || []).map((s) => s.id)));
	const pendingIds = $derived(new Set((health?.pending || []).map((s) => s.id)));

	function evText(e) {
		if (typeof e === 'string') return e;
		if (e && typeof e === 'object') {
			const src = e.source || e.step_id || e.url || '';
			const claim = e.claim || e.summary || e.text || '';
			if (src && claim) return `${src} — ${claim}`;
			return claim || src || JSON.stringify(e);
		}
		return String(e);
	}

	function getFocusId() {
		try { return new URL(page.url).searchParams.get('focus'); } catch { try { return new URL(window.location.href).searchParams.get('focus'); } catch { return null; } }
	}

	let focusedId = $state(null);

	function applyFocus() {
		const fid = getFocusId();
		if (!fid) return;
		// if memo exists, select it; then scroll
		const found = memos.find((m) => m.id === fid);
		if (found) select(fid);
		tick().then(() => {
			const el = document.getElementById('memo-' + fid);
			if (el) {
				el.scrollIntoView({ behavior: 'smooth', block: 'center' });
				focusedId = fid;
				setTimeout(() => { if (focusedId === fid) focusedId = null; }, 2500);
			}
		});
	}

	async function refresh() {
		try {
			const [r, h] = await Promise.all([api.memos.list(), api.memos.health()]);
			memos = r.memos || [];
			health = h;
			if (!selectedId && memos.length) select(memos[0].id);
			if (selectedId && !memos.some((m) => m.id === selectedId)) select(memos[0]?.id || null);
			applyFocus();
		} catch (e) {
			error = e.message;
		}
	}

	onMount(async () => {
		try {
			await refresh();
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
			applyFocus();
		}
	});

	// afterNavigate registers via onMount internally, so it must be called during
	// component initialisation — calling it from inside the onMount callback above
	// throws `lifecycle_outside_component` and aborts focus restoration.
	afterNavigate(() => applyFocus());

	function select(id) {
		selectedId = id;
		const m = memos.find((x) => x.id === id);
		selected = m
			? {
					id: m.id,
					symbol: m.symbol || '',
					thesis: m.thesis || '',
					evidence_trail: (m.evidence_trail || []).slice(),
					catalysts: m.catalysts || '',
					risks: m.risks || '',
					sizing: m.sizing || '',
					status: m.status || 'watch',
					notes: m.notes || '',
					plan_id: m.plan_id || ''
				}
			: null;
	}

	async function newMemo() {
		error = '';
		saving = true;
		try {
			const m = await api.memos.save({ symbol: '' });
			await refresh();
			select(m.id);
			toast.success(`Memo ${m.id} created.`);
		} catch (e) {
			error = e.message;
		} finally {
			saving = false;
		}
	}

	async function save() {
		if (!selected) return;
		error = '';
		saving = true;
		try {
			await api.memos.save(selected);
			await refresh();
			toast.success('Memo saved.');
		} catch (e) {
			error = e.message;
		} finally {
			saving = false;
		}
	}

	async function changeStatus(e) {
		if (!selected) return;
		const next = e.currentTarget.value;
		if (next === selected.status) return;
		error = '';
		try {
			const updated = await api.memos.status(selected.id, next);
			selected.status = updated.status;
			await refresh();
			toast.success(`Status → ${STATUS_LABELS[updated.status] || updated.status}.`);
		} catch (err) {
			error = err.message;
			e.currentTarget.value = selected.status;
		}
	}

	function addEvidence() {
		if (!selected) return;
		const text = evidenceDraft.trim();
		if (!text) return;
		selected.evidence_trail = [...selected.evidence_trail, { source: 'note', claim: text }];
		evidenceDraft = '';
	}

	function removeEvidence(i) {
		if (!selected) return;
		selected.evidence_trail = selected.evidence_trail.filter((_, idx) => idx !== i);
	}
</script>

<PageHeader
	title="Research Memos"
	description="Every trade idea becomes a structured research memo: thesis → evidence trail → catalysts → risks → sizing → status. One-shot briefs compound into a knowledge base."
>
	{#snippet actions()}
		<Button onclick={newMemo} disabled={saving}>New memo</Button>
	{/snippet}
</PageHeader>

{#if error}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}

<AsyncState loading={!loaded}>
	<div class="space-y-6">
		{#if health}
			<div class="grid gap-3 sm:grid-cols-3 lg:grid-cols-5">
				<StatCard label="Total memos" value={String(health.total)} />
				{#each STATUSES as s (s)}
					<StatCard label={STATUS_LABELS[s]} value={String(health.by_status?.[s] || 0)} />
				{/each}
			</div>

			<div class="grid gap-4 lg:grid-cols-2">
				<SectionCard title="Stale" description="{health.stale.length} not updated in 7+ days">
					{#if !health.stale.length}
						<p class="text-xs text-muted-foreground">No stale memos.</p>
					{:else}
						<ul class="flex flex-col gap-1.5">
							{#each health.stale as s (s.id)}
								<li>
									<button
										type="button"
										class="flex w-full items-center gap-2 rounded-md border border-border px-2 py-1.5 text-left text-xs transition-colors hover:border-primary"
										onclick={() => select(s.id)}
									>
										<StatusBadge tone={statusTone(s.status)}>
											{STATUS_LABELS[s.status] || s.status}
										</StatusBadge>
										<span class="tnum font-semibold">{s.symbol || '—'}</span>
										<span class="tnum ml-auto text-[11px] text-muted-foreground">{s.updated_at}</span>
									</button>
								</li>
							{/each}
						</ul>
					{/if}
				</SectionCard>

				<SectionCard title="Pending" description="{health.pending.length} incomplete memos">
					{#if !health.pending.length}
						<p class="text-xs text-muted-foreground">No pending memos.</p>
					{:else}
						<ul class="flex flex-col gap-1.5">
							{#each health.pending as p (p.id)}
								<li>
									<button
										type="button"
										class="flex w-full items-center gap-2 rounded-md border border-border px-2 py-1.5 text-left text-xs transition-colors hover:border-primary"
										onclick={() => select(p.id)}
									>
										<StatusBadge tone={statusTone(p.status)}>
											{STATUS_LABELS[p.status] || p.status}
										</StatusBadge>
										<span class="tnum font-semibold">{p.symbol || '—'}</span>
										<span class="ml-auto text-[11px] text-muted-foreground">
											missing {(p.missing || []).join(', ')}
										</span>
									</button>
								</li>
							{/each}
						</ul>
					{/if}
				</SectionCard>
			</div>
		{/if}

		{#if !memos.length}
			<EmptyState
				title="No research memos yet"
				description="Turn a trade idea into its first structured memo."
			>
				{#snippet action()}
					<Button onclick={newMemo} disabled={saving}>New memo</Button>
				{/snippet}
			</EmptyState>
		{:else}
			<div class="grid items-start gap-4 lg:grid-cols-[320px_minmax(0,1fr)]">
				<SectionCard title="Memos" flush>
					{#snippet actions()}
						<Button size="sm" onclick={newMemo} disabled={saving}>New</Button>
					{/snippet}
					<ScrollArea class="h-[70vh]">
						<ul class="flex flex-col gap-2 p-3">
							{#each memos as m (m.id)}
								<li id={"memo-" + m.id}>
									<button
										type="button"
										class={cn(
											'flex w-full flex-col gap-1.5 rounded-md border bg-background px-3 py-2.5 text-left transition-colors',
											m.id === selectedId ? 'border-primary ring-2 ring-primary/25' : 'border-border hover:border-primary',
											staleIds.has(m.id) && 'border-l-2 border-l-warn',
											focusedId === m.id && 'ring-2 ring-primary/40'
										)}
										onclick={() => select(m.id)}
									>
										<div class="flex items-center justify-between gap-2">
											<span class="tnum font-bold">{m.symbol || '—'}</span>
											<StatusBadge tone={statusTone(m.status)}>
												{STATUS_LABELS[m.status] || m.status}
											</StatusBadge>
										</div>
										<div class="line-clamp-2 text-xs text-muted-foreground">
											{m.thesis || 'No thesis yet'}
										</div>
										<div class="flex items-center gap-2">
											<span class="tnum text-[11px] text-muted-foreground">{m.updated_at}</span>
											{#if staleIds.has(m.id)}
												<span class="text-[10px] uppercase tracking-wider text-warn">stale</span>
											{/if}
											{#if pendingIds.has(m.id)}
												<span class="text-[10px] uppercase tracking-wider text-info">incomplete</span>
											{/if}
										</div>
									</button>
								</li>
							{/each}
						</ul>
					</ScrollArea>
				</SectionCard>

				{#if selected}
					<SectionCard title="Memo {selected.id}" class="min-w-0">
						{#snippet actions()}
							<StatusBadge tone={statusTone(selected.status)}>
								{STATUS_LABELS[selected.status] || selected.status}
							</StatusBadge>
							<select
								class="h-7 cursor-pointer rounded-md border border-input bg-secondary px-2 text-xs text-foreground outline-none focus-visible:border-ring"
								value={selected.status}
								aria-label="Memo status"
								onchange={changeStatus}
							>
								{#each STATUSES as s (s)}
									<option value={s}>{STATUS_LABELS[s]}</option>
								{/each}
							</select>
							<Button size="sm" onclick={save} disabled={saving}>Save</Button>
						{/snippet}

						<div class="grid gap-3 lg:grid-cols-2">
							<div class="grid gap-1.5">
								<Label for="memo-symbol">Symbol</Label>
								<Input id="memo-symbol" type="text" placeholder="e.g. SPY" bind:value={selected.symbol} />
							</div>
							<div class="grid gap-1.5">
								<Label for="memo-plan">Plan / idea link (plan_id)</Label>
								<Input id="memo-plan" type="text" placeholder="optional plan id" bind:value={selected.plan_id} />
							</div>
						</div>

						<div class="mt-3 grid gap-1.5">
							<Label for="memo-thesis">Thesis</Label>
							<Textarea
								id="memo-thesis"
								rows="4"
								placeholder="The investment thesis — the 'why' behind the trade."
								bind:value={selected.thesis}
							/>
						</div>

						<div class="mt-3 grid gap-3 lg:grid-cols-2">
							<div class="grid gap-1.5">
								<Label for="memo-catalysts">Catalysts</Label>
								<Textarea
									id="memo-catalysts"
									rows="3"
									placeholder="What could move this in the near term?"
									bind:value={selected.catalysts}
								/>
							</div>
							<div class="grid gap-1.5">
								<Label for="memo-risks">Risks</Label>
								<Textarea
									id="memo-risks"
									rows="3"
									placeholder="What could go wrong?"
									bind:value={selected.risks}
								/>
							</div>
						</div>

						<div class="mt-3 grid gap-1.5">
							<Label for="memo-sizing">Sizing</Label>
							<Input
								id="memo-sizing"
								type="text"
								placeholder="Position size / risk allocation"
								bind:value={selected.sizing}
							/>
						</div>

						<div class="mt-4">
							<div class="text-[11.5px] font-semibold uppercase tracking-wider text-muted-foreground">
								Evidence trail
							</div>
							{#if !selected.evidence_trail.length}
								<p class="mt-1.5 text-xs text-muted-foreground">
									No evidence yet — add citations backing the thesis.
								</p>
							{:else}
								<ul class="mt-2 flex flex-col gap-1.5">
									{#each selected.evidence_trail as e, i (i)}
										<li
											class="flex max-w-3xl items-start justify-between gap-2 rounded-md border border-border bg-secondary px-2.5 py-1.5 text-xs"
										>
											<span class="min-w-0 break-words">{evText(e)}</span>
											<Button
												variant="ghost"
												size="icon-xs"
												class="shrink-0 text-muted-foreground hover:text-destructive"
												aria-label="Remove evidence {i + 1}"
												onclick={() => removeEvidence(i)}
											>
												×
											</Button>
										</li>
									{/each}
								</ul>
							{/if}
							<div class="mt-2 flex items-center gap-2">
								<Input
									id="memo-evidence-input"
									type="text"
									aria-label="Add a citation or source"
									placeholder="Add a citation / source…"
									bind:value={evidenceDraft}
									onkeydown={(e) => { if (e.key === 'Enter') addEvidence(); }}
								/>
								<Button variant="outline" size="sm" class="shrink-0" onclick={addEvidence}>Add</Button>
							</div>
						</div>

						<div class="mt-3 grid gap-1.5">
							<Label for="memo-notes">Notes</Label>
							<Textarea
								id="memo-notes"
								rows="3"
								placeholder="Free-form notes, next steps…"
								bind:value={selected.notes}
							/>
						</div>
					</SectionCard>
				{/if}
			</div>
		{/if}
	</div>
</AsyncState>

