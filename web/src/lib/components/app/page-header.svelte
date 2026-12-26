<script>
	/**
	 * PageHeader — the top of every page: title, one-line description, actions.
	 *
	 * Standardising this is most of what makes a set of pages look like one
	 * product rather than 37 separate ones.
	 *
	 *   <PageHeader title="Plans" description="Saved trade plans">
	 *     {#snippet actions()}<Button>New</Button>{/snippet}
	 *   </PageHeader>
	 */
	import { cn } from '$lib/utils.js';

	let { title, description = '', class: className = '', actions, children } = $props();
</script>

<div class={cn('mb-6 flex flex-wrap items-start justify-between gap-4', className)}>
	<div class="min-w-0">
		<h1 class="text-2xl font-semibold tracking-tight">{title}</h1>
		{#if description}
			<p class="mt-1 text-sm text-muted-foreground">{description}</p>
		{/if}
		{#if children}
			<div class="mt-3">{@render children()}</div>
		{/if}
	</div>
	{#if actions}
		<div class="flex shrink-0 flex-wrap items-center gap-2">{@render actions()}</div>
	{/if}
</div>
