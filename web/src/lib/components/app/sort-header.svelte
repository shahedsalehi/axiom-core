<script lang="ts">
	/**
	 * SortHeader — a clickable `<th>` for a sortable table.
	 *
	 * The page owns the sort state; this component owns the interaction and the
	 * accessibility. It is a thin wrapper over shadcn's `TableHead` with a real
	 * `<button>` inside, so the column is reachable and operable by keyboard, and
	 * it reports `aria-sort` on itself (only the sorted column may carry it).
	 *
	 * Clicking a new column sorts it ascending; clicking the active column cycles
	 * asc → desc → asc. The change comes back through `onsort`:
	 *
	 * ```svelte
	 * let sortKey = $state('when');
	 * let sortDirection = $state<'asc' | 'desc'>('desc');
	 * const rows = $derived(sortRows(experiments, byPath(fieldFor(sortKey)), { direction: sortDirection }));
	 *
	 * <SortHeader column="when" label="When" sortKey={sortKey} direction={sortDirection}
	 *   onsort={(column, direction) => { sortKey = column; sortDirection = direction; }} />
	 * ```
	 *
	 * `class` is passed to the `<th>` (use it for width/mono); alignment has its
	 * own `align` prop because the button must fill the cell, not shrink to it.
	 */
	import { cn } from '$lib/utils.js';
	import { TableHead } from '$lib/components/ui/table/index.js';
	import { nextSort } from '$lib/sort-rows.js';
	import IconAsc from '@lucide/svelte/icons/chevron-up';
	import IconDesc from '@lucide/svelte/icons/chevron-down';
	import IconNone from '@lucide/svelte/icons/chevrons-up-down';

	let {
		/** Identifies this column to the caller (passed back through `onsort`). */
		column,
		/** Visible header text; `srOnly` hides it visually but keeps it announced. */
		label = '',
		srOnly = false,
		/** The caller's current sort state. */
		sortKey = null,
		direction = null,
		/** `(column, nextDirection) => void` — the caller stores it. */
		onsort,
		align = 'left',
		class: className = ''
	} = $props();

	const active = $derived(sortKey === column && (direction === 'asc' || direction === 'desc'));
	const mine = $derived(active ? direction : null);
	const ariaSort = $derived(mine === 'asc' ? 'ascending' : mine === 'desc' ? 'descending' : undefined);
	const right = $derived(align === 'right');

	/** Name the action, not the state, so the button says what a click will do. */
	const hint = $derived(
		mine === 'asc' ? 'sorted ascending, activate to reverse' : mine === 'desc' ? 'sorted descending, activate to reverse' : 'activate to sort ascending'
	);

	function choose() {
		const next = nextSort(column, sortKey, direction);
		onsort?.(column, next.direction);
	}
</script>

<TableHead
	aria-sort={ariaSort}
	class={cn(
		'!bg-card px-0', // opaque: a sticky header must paint over the rows it covers
		right && 'text-right',
		className
	)}
>
	<button
		type="button"
		class={cn(
			'flex h-full w-full items-center gap-1 px-2 -my-2 py-2 text-left font-medium select-none',
			'hover:text-primary focus-visible:ring-[3px] focus-visible:ring-ring/50 focus-visible:outline-none',
			right && 'justify-end text-right',
			mine ? 'text-foreground' : 'text-muted-foreground'
		)}
		aria-label={`${label || column} — ${hint}`}
		onclick={choose}
	>
		<span class={cn(srOnly && 'sr-only')}>{label}</span>
		{#if mine === 'asc'}
			<IconAsc class="size-3.5 shrink-0" aria-hidden="true" />
		{:else if mine === 'desc'}
			<IconDesc class="size-3.5 shrink-0" aria-hidden="true" />
		{:else}
			<IconNone class="size-3.5 shrink-0 opacity-50" aria-hidden="true" />
		{/if}
	</button>
</TableHead>
