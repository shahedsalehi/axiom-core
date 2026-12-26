<script lang="ts">
	/**
	 * EmptyState — "there is nothing here, and here is what to do about it".
	 *
	 * A blank panel reads as a bug. This gives every empty list the same
	 * explanation plus, optionally, the action that fills it.
	 *
	 * The props are declared as a TYPE rather than destructured in the script on
	 * purpose: Svelte 5 rejects a `{#snippet action()}` (or `icon`) that shadows a
	 * prop of the same name — "This snippet is shadowing the prop `action`" — and
	 * both names are the DESIGN.md vocabulary, so the snippet keeps them.
	 */
	import { cn } from '$lib/utils.js';
	import type { Snippet } from 'svelte';

	interface Props {
		icon?: Snippet | null;
		title?: string;
		description?: string;
		class?: string;
		/** Optional action rendered under the description (usually a Button). */
		action?: Snippet | null;
	}

	let { icon = null, title = 'Nothing here yet', description = '', class: className = '', action = null }: Props =
		$props();
</script>

<div class={cn('flex flex-col items-center justify-center px-6 py-14 text-center', className)}>
	{#if icon}
		<div class="mb-3 text-muted-foreground">
			{@render icon()}
		</div>
	{/if}
	<p class="text-sm font-medium">{title}</p>
	{#if description}
		<p class="mt-1 max-w-sm text-sm text-muted-foreground">{description}</p>
	{/if}
	{#if action}
		<div class="mt-4">{@render action()}</div>
	{/if}
</div>
