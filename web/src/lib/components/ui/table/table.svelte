<script lang="ts">
	import { cn, type WithElementRef } from "$lib/utils.js";
	import type { HTMLTableAttributes } from "svelte/elements";

	let {
		ref = $bindable(null),
		/**
		 * Opt in to a sticky header. The container is what `position: sticky`
		 * resolves against, so a header sticks to the top of THIS box — which is
		 * only useful once the box itself scrolls. `sticky` gives it a bounded
		 * height (`--table-max-h`) and vertical scrolling to match, so the header
		 * pins while the rows move under it. Pass a max-height via `class`
		 * (e.g. `class="max-h-[70vh]"`) when the default is not right.
		 */
		sticky = false,
		class: className,
		children,
		...restProps
	}: WithElementRef<HTMLTableAttributes> & { sticky?: boolean } = $props();
</script>

<div
	data-slot="table-container"
	class={cn('relative w-full overflow-x-auto', sticky && 'max-h-[var(--table-max-h,70vh)] overflow-y-auto')}
>
	<table bind:this={ref} data-slot="table" class={cn("w-full caption-bottom text-sm", className)} {...restProps}>
		{@render children?.()}
	</table>
</div>
