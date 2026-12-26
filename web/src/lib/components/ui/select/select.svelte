<script lang="ts">
	import { Select as SelectPrimitive } from "bits-ui";
	import type { Snippet } from "svelte";
	import SelectTrigger from "./select-trigger.svelte";
	import SelectContent from "./select-content.svelte";
	import SelectItem from "./select-item.svelte";
	import SelectValue from "./select-value.svelte";

	type SelectItemOption = { value: string; label: string; disabled?: boolean };

	/**
	 * The shadcn root wrapper. bits-ui's `Root` renders only its children, so a bare
	 * `<Select type="single" items={…} />` used to render **nothing at all**. The
	 * shorthand is real here: when `items` is supplied and no `children` snippet is,
	 * the component renders its own trigger, value and list. Composition still wins
	 * when a caller passes children.
	 */
	let {
		open = $bindable(false),
		value = $bindable(),
		items = [] as SelectItemOption[],
		placeholder = "Select an option",
		class: className = "",
		children,
		...restProps
	}: Omit<SelectPrimitive.RootProps, "children"> & {
		items?: SelectItemOption[];
		placeholder?: string;
		class?: string;
		children?: Snippet;
	} = $props();
</script>

<SelectPrimitive.Root
	bind:open
	bind:value={value as never}
	{...(restProps as SelectPrimitive.RootProps)}
>
	{#if children}
		{@render children()}
	{:else}
		<SelectTrigger class={className} disabled={items.length === 0}>
			<SelectValue {placeholder} />
		</SelectTrigger>
		<SelectContent>
			{#each items as item (item.value)}
				<SelectItem value={item.value} label={item.label} disabled={item.disabled}>
					{item.label}
				</SelectItem>
			{/each}
		</SelectContent>
	{/if}
</SelectPrimitive.Root>
