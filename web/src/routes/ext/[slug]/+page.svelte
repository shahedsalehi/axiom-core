<script>
	/**
	 * Generic declarative UI host for Axiom extension plugins (/ext/[slug]).
	 */
	import { page } from '$app/state';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import PluginBlock from '$lib/components/app/PluginBlock.svelte';
	import * as Alert from '$lib/components/ui/alert/index.js';
	import { Button } from '$lib/components/ui/button/index.js';

	const slug = $derived(page.params.slug);
	const viewId = $derived(page.url.searchParams.get('view') || '');

	let loading = $state(true);
	let error = $state('');
	let payload = $state(null);

	const activeBlocks = $derived.by(() => {
		const spec = payload?.spec;
		if (!spec) return [];
		if (Array.isArray(spec.blocks)) return spec.blocks;
		if (Array.isArray(spec.views) && spec.views.length > 0) {
			const match = viewId
				? spec.views.find((v) => v.id === viewId)
				: spec.views[0];
			return match?.blocks || [];
		}
		return [];
	});

	const title = $derived(
		payload?.ui?.label || payload?.spec?.title || slug
	);
	const subtitle = $derived(
		payload?.spec?.subtitle || payload?.description || ''
	);

	async function load() {
		loading = true;
		error = '';
		try {
			const res = await api.extPlugins.ui(slug, viewId || undefined);
			if (!res || res.ok === false) {
				throw new Error(res?.error || `Plugin '${slug}' has no active UI panel.`);
			}
			payload = res;
		} catch (e) {
			error = e?.message || String(e);
			payload = null;
		} finally {
			loading = false;
		}
	}

	$effect(() => {
		// Re-fetch when navigating between plugins or views.
		void slug;
		void viewId;
		load();
	});
</script>

<div class="space-y-4">
	<PageHeader {title} {subtitle}>
		{#snippet actions()}
			{#if payload?.tier === 'experimental'}
				<StatusBadge tone="warn">Experimental</StatusBadge>
			{:else if payload?.tier === 'reference'}
				<StatusBadge tone="info">Reference</StatusBadge>
			{/if}
			<Button variant="outline" size="sm" href="/plugins">Manage Plugins</Button>
			<Button variant="outline" size="sm" onclick={load} disabled={loading}>Refresh</Button>
		{/snippet}
	</PageHeader>

	{#if payload?.tier === 'experimental'}
		<Alert.Root>
			<Alert.Title>Experimental Example Plugin</Alert.Title>
			<Alert.Description>
				This optional plugin is provided as a working example and may rely on heuristics or platform-specific features.
			</Alert.Description>
		</Alert.Root>
	{/if}

	<AsyncState {loading} {error} onRetry={load}>
		{#if payload?.ui?.links?.length}
			<div class="mb-4 flex flex-wrap gap-2">
				{#each payload.ui.links as link (link.href)}
					<Button size="sm" variant="default" href={link.href}>
						Open {link.label}
					</Button>
				{/each}
			</div>
		{/if}
		{#if !payload || activeBlocks.length === 0}
			<EmptyState
				title="No UI blocks declared"
				description={`Plugin '${slug}' is active but returned no declarative UI blocks for this view.`}
			/>
		{:else}
			{#if Array.isArray(payload.spec?.views) && payload.spec.views.length > 1}
				<div class="flex flex-wrap gap-2">
					{#each payload.spec.views as v (v.id)}
						{@const isSelected = (viewId || payload.spec.views[0].id) === v.id}
						<Button
							size="sm"
							variant={isSelected ? 'default' : 'outline'}
							href={`/ext/${encodeURIComponent(slug)}?view=${encodeURIComponent(v.id)}`}
						>
							{v.title}
						</Button>
					{/each}
				</div>
			{/if}

			<div class="space-y-4">
				{#each activeBlocks as block, idx (`${slug}-${block.type}-${idx}`)}
					<PluginBlock {block} {slug} onRefresh={load} />
				{/each}
			</div>
		{/if}
	</AsyncState>
</div>
