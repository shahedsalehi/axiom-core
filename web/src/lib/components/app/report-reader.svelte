<script>
	import ListIcon from '@lucide/svelte/icons/list';
	import Markdown from '$lib/components/Markdown.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import {
		Collapsible,
		CollapsibleContent,
		CollapsibleTrigger
	} from '$lib/components/ui/collapsible/index.js';
	import { renderMarkdown } from '$lib/markdown.js';
	import { cn } from '$lib/utils.js';

	let { content = '' } = $props();
	const toc = $derived(buildToc(renderMarkdown(content).headings));

	/** Outline depth → indent utility. Deeper than three levels stops indenting. */
	const TOC_INDENT = ['ps-0', 'ps-3', 'ps-6'];

	/**
	 * The outline the rail actually shows: the report's own h2–h4 sections (its
	 * h1 is the report title, which the page already carries), or every level when
	 * the report has no h2 sections at all. Fewer than three headings is not
	 * structure worth a rail.
	 */
	function buildToc(headings) {
		const all = headings || [];
		const sections = all.filter((h) => h.level >= 2);
		const use = sections.length >= 3 ? sections : all;
		if (use.length < 3) return [];
		const min = Math.min(...use.map((h) => h.level));
		return use.map((h) => ({ ...h, depth: Math.min(h.level - min, 2) }));
	}
</script>

<!-- The contents rail, built from the headings the renderer gave ids
     to. Both branches render the same snippet: on narrow screens it is
     a disclosure above the report (so the first paragraph is still the
     first thing you see), on wide screens a sticky rail beside it. -->
{#snippet contents()}
	<nav aria-label="Report contents">
		<ul class="space-y-1">
			{#each toc as h (h.id)}
				<li>
					<a
						href={`#${h.id}`}
						title={h.text}
						class={cn(
							'block truncate text-xs leading-relaxed text-muted-foreground hover:text-foreground hover:underline',
							TOC_INDENT[h.depth]
						)}
					>
						{h.text}
					</a>
				</li>
			{/each}
		</ul>
	</nav>
{/snippet}

<div class="xl:grid xl:grid-cols-[minmax(0,1fr)_15rem] xl:items-start xl:gap-8">
	{#if toc.length}
		<Collapsible class="mb-4 xl:hidden">
			<CollapsibleTrigger>
				{#snippet child({ props })}
					<Button variant="outline" size="sm" class="w-full justify-between" {...props}>
						<span class="flex items-center gap-1.5">
							<ListIcon class="size-3.5" />
							Contents · {toc.length}
						</span>
						<span aria-hidden="true" class="text-muted-foreground">▾</span>
					</Button>
				{/snippet}
			</CollapsibleTrigger>
			<CollapsibleContent>
				<div class="mt-2 rounded-lg border bg-muted/20 p-3">
					{@render contents()}
				</div>
			</CollapsibleContent>
		</Collapsible>

		<!-- `order-2`/`order-1` (wide screens only) keeps the rail on the
		     right of the report while the narrow disclosure stays above it. -->
		<aside class="hidden xl:sticky xl:top-20 xl:order-2 xl:block">
			<p class="mb-2 text-xs font-semibold tracking-wider text-muted-foreground uppercase">
				On this page
			</p>
			<div class="max-h-[calc(100vh-9rem)] overflow-y-auto pe-2">
				{@render contents()}
			</div>
		</aside>
	{/if}

	<div class="min-w-0 max-w-[78ch] lg:max-w-[90ch] xl:max-w-none xl:order-1">
		<Markdown content={content} />
	</div>
</div>
