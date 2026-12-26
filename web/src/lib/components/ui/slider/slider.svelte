<script lang="ts">
	import { Slider as SliderPrimitive } from "bits-ui";
	import { cn, type WithoutChildrenOrChild } from "$lib/utils.js";

	let {
		ref = $bindable(null),
		value = $bindable(),
		orientation = "horizontal",
		class: className,
		...restProps
	}: WithoutChildrenOrChild<SliderPrimitive.RootProps> = $props();
</script>

<!--
Discriminated Unions + Destructing (required for bindable) do not
get along, so we shut typescript up by casting `value` to `never`.
-->
<SliderPrimitive.Root
	bind:ref
	bind:value={value as never}
	data-slot="slider"
	{orientation}
	class={cn(
		"data-disabled:opacity-50 relative flex w-full touch-none items-center select-none"
				+ " data-[orientation=vertical]:h-full data-[orientation=vertical]:min-h-40"
				+ " data-[orientation=vertical]:w-auto data-[orientation=vertical]:flex-col",
		className
	)}
	{...restProps}
>
	{#snippet children({ thumbItems })}
		<!--
			Data-attribute variants MUST use the bracket form. `data-horizontal:h-1` is not a
			Tailwind v4 variant and compiles to nothing, so the track had no height and the range
			had no fill -- the slider read as a faint line with no indicator. It fails open: no
			build error, no type error, no console error. Same trap as the Tabs bug in AGENTS.md.
		-->
		<span
			data-slot="slider-track"
			data-orientation={orientation}
			class={cn(
				"bg-muted border-border relative grow overflow-hidden rounded-full border",
				"data-[orientation=horizontal]:h-2 data-[orientation=horizontal]:w-full",
				"data-[orientation=vertical]:h-full data-[orientation=vertical]:w-2"
			)}
		>
			<SliderPrimitive.Range
				data-slot="slider-range"
				class={cn(
					"bg-primary absolute select-none",
					// Driven by the custom properties bits-ui sets on the root, so the fill needs
					// no data variant and cannot silently lose its geometry the way the track did.
					"data-[orientation=horizontal]:h-full",
					"data-[orientation=vertical]:w-full"
				)}
			/>
		</span>
		{#each thumbItems as thumb (thumb.index)}
			<SliderPrimitive.Thumb
				data-slot="slider-thumb"
				index={thumb.index}
				class={cn(
					"border-primary bg-background relative block size-4 shrink-0 rounded-full border-2",
					"shadow-sm transition-[color,box-shadow] select-none",
					"hover:ring-primary/30 hover:ring-4",
					"focus-visible:ring-primary/40 focus-visible:ring-4 focus-visible:outline-hidden",
					"active:ring-primary/40 active:ring-4",
					"after:absolute after:-inset-2",
					"disabled:pointer-events-none disabled:opacity-50"
				)}
			/>
		{/each}
	{/snippet}
</SliderPrimitive.Root>
