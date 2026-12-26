<script>
	/**
	 * Shared report — the public, read-only view of a research report.
	 *
	 * IMPORTANT: this page may be opened by someone who is not logged in, so it
	 * must not assume auth state, must not gate on `/api/auth/me`, and must not
	 * add any write action. The only call is the same public api.share(share_id)
	 * as before; the layout now just follows the design system (PageHeader,
	 * SectionCard, StatusBadge, AsyncState) with a readable measure for the
	 * long-form markdown.
	 */
	import { onMount } from 'svelte';
	import { page } from '$app/state';
	import { api } from '$lib/api';
	import Markdown from '$lib/components/Markdown.svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';

	let share = $state(null);
	let error = $state('');
	let loaded = $state(false);

	/** Critic score (0-10) → StatusBadge tone. */
	function scoreTone(score) {
		if (score == null) return 'muted';
		if (score >= 7) return 'gain';
		if (score >= 4) return 'warn';
		return 'loss';
	}

	function sharedAt(ts) {
		if (!ts) return '';
		try {
			return new Date(ts * 1000).toLocaleString();
		} catch {
			return String(ts);
		}
	}

	const description = $derived(
		share
			? `Shared research report${share.provider ? ` · ${share.provider}` : ''}${share.ts ? ` · ${sharedAt(share.ts)}` : ''}`
			: 'Shared research report'
	);

	onMount(async () => {
		try {
			const { share_id } = page.params;
			share = await api.share(share_id);
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	});
</script>

<svelte:head><title>{share ? `${share.title} — Axiom` : 'Shared report — Axiom'}</title></svelte:head>

<div class="mx-auto max-w-[80ch]">
	<PageHeader title={share?.title || 'Shared research report'} {description}>
		{#snippet actions()}
			<div class="flex flex-wrap items-center gap-2">
				<StatusBadge tone="muted">Read-only</StatusBadge>
				<Button variant="secondary" size="sm" href="/research">← View full report on Axiom</Button>
			</div>
		{/snippet}
	</PageHeader>

	<AsyncState
		loading={!loaded}
		error={error}
		isEmpty={loaded && !error && !share}
		rows={5}
		emptyTitle="Share not found"
		emptyDescription="This share link was removed or has expired."
	>
		{#snippet empty()}
			<EmptyState
				title="Share not found or removed"
				description="This share link was removed or has expired. Ask the author for a new one."
			/>
		{/snippet}

		{#if share}
			<h2 class="mb-4 text-2xl font-semibold tracking-tight text-balance">{share.title}</h2>

			<div class="space-y-6">
				{#if share.critique}
					<SectionCard title="Critic pass (Risk &amp; Caveats)">
						{#snippet actions()}
							{#if share.critique.score != null}
								<StatusBadge tone={scoreTone(share.critique.score)}>score {share.critique.score}/10</StatusBadge>
							{/if}
						{/snippet}
						{#if share.critique.verdict}
							<p class="mb-3 text-xs italic text-muted-foreground">{share.critique.verdict}</p>
						{/if}
						<div class="grid gap-4 sm:grid-cols-2">
							<div>
								<h5 class="mb-1.5 text-xs font-semibold text-loss">Risks</h5>
								<ul class="list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
									{#each share.critique.risks || [] as r (r)}<li>{r}</li>{/each}
								</ul>
							</div>
							<div>
								<h5 class="mb-1.5 text-xs font-semibold text-warn">Caveats</h5>
								<ul class="list-disc pl-5 text-xs leading-relaxed text-muted-foreground">
									{#each share.critique.caveats || [] as c (c)}<li>{c}</li>{/each}
								</ul>
							</div>
						</div>
					</SectionCard>
				{/if}

				<SectionCard>
					<Markdown content={share.report} className="max-w-[78ch] break-words" />
				</SectionCard>
			</div>
		{/if}
	</AsyncState>
</div>
