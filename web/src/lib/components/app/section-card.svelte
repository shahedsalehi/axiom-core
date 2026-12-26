<script>
	/**
	 * SectionCard — a titled panel. The standard container for a block of content.
	 *
	 * Cards are everywhere in this app; consistent padding and header treatment is
	 * most of what makes pages read as one system. Pass `flush` when the body is a
	 * table that should meet the card edges.
	 */
	import { cn } from '$lib/utils.js';

	let {
		title = '',
		description = '',
		flush = false,
		/**
		 * `overflow-hidden` (the default) is what clips the card's rounded corners.
		 * It also defeats `position: sticky` in anything inside the card — any
		 * `overflow: hidden` ancestor does. Pass `overflow="visible"` when the card
		 * holds a table whose header must stick while the page scrolls; the rounded
		 * corners stay, only the clipping goes.
		 *
		 * Sticky headers inside a card that scrolls ITSELF (a `max-h-…` table) are
		 * unaffected: that table's own overflow container is the sticky context.
		 */
		overflow = 'hidden',
		class: className = '',
		actions,
		children
	} = $props();
</script>

<div class={cn(overflow === 'visible' ? 'overflow-visible' : 'overflow-hidden', 'rounded-lg border bg-card', className)}>
	{#if title || actions}
		<div class="flex items-center justify-between gap-3 border-b px-4 py-3">
			<div class="min-w-0">
				{#if title}
					<h2 class="truncate text-sm font-semibold">{title}</h2>
				{/if}
				{#if description}
					<p class="mt-0.5 truncate text-xs text-muted-foreground">{description}</p>
				{/if}
			</div>
			{#if actions}
				<div class="flex shrink-0 items-center gap-2">{@render actions()}</div>
			{/if}
		</div>
	{/if}
	<div class={cn(!flush && 'p-4')}>
		{@render children?.()}
	</div>
</div>
