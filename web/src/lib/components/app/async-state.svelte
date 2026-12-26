<script lang="ts">
	/**
	 * AsyncState — one place that decides what to show while data loads.
	 *
	 * Every page in this app fetches, then has to render loading / error / empty /
	 * content. Done per-page that is four branches repeated 37 times, and it drifts
	 * (different spinners, different error styling, missing empty states). This
	 * collapses it to:
	 *
	 *   <AsyncState {loading} {error} emptyWhen={!rows.length}>
	 *     {#snippet empty()}…{/snippet}
	 *     …content…
	 *   </AsyncState>
	 *
	 * `retry` renders a Retry button when provided.
	 *
	 * WHY THE PROPS ARE DECLARED AS A TYPE AND NOT DESTRUCTURED IN THE SCRIPT:
	 * Svelte 5 rejects *any* prop whose name a child snippet reuses — including a
	 * `{#snippet empty()}` passed into the component — with "This snippet is
	 * shadowing the prop `empty` with the same name". The empty state genuinely
	 * does need to be called `empty` (that is the vocabulary in DESIGN.md), so the
	 * props live in a type-only declaration in the module script instead, and the
	 * template reads them through `interface Props`. Nothing runtime changes.
	 *
	 * The boolean that decides "show the empty state" is therefore `emptyWhen` (the
	 * declarative form reads best at the call site) with `isEmpty` as a synonym.
	 */
	import Alert from '$lib/components/ui/alert/alert.svelte';
	import { Skeleton } from '$lib/components/ui/skeleton/index.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import EmptyState from './empty-state.svelte';
	import type { Snippet } from 'svelte';

	interface Props {
		loading?: boolean;
		error?: string;
		/** Show the empty state. Prefer `emptyWhen={…}` at the call site. */
		isEmpty?: boolean;
		emptyWhen?: boolean;
		rows?: number;
		retry?: (() => void) | null;
		emptyTitle?: string;
		emptyDescription?: string;
		emptyIcon?: Snippet | null;
		children?: Snippet;
		/** The empty-state body. This name is the public API — see the note above. */
		empty?: Snippet;
	}

	let {
		loading = false,
		error = '',
		isEmpty = false,
		emptyWhen = undefined,
		rows = 4,
		retry = null,
		emptyTitle = 'Nothing here yet',
		emptyDescription = '',
		emptyIcon = null,
		children,
		empty: emptyContent
	}: Props = $props();

	const showEmpty = $derived(emptyWhen !== undefined ? emptyWhen : isEmpty);
</script>

{#if error}
	<!-- Error outranks loading on purpose. A page that forgets to clear `loading` in a
	     catch/finally used to show skeletons forever while the API was returning 500s. -->
	<Alert variant="destructive" title="Couldn't load this" description={error}>
		{#if retry}
			<Button variant="outline" size="sm" class="mt-3" onclick={retry}>Retry</Button>
		{/if}
	</Alert>
{:else if loading}
	<div class="space-y-3" aria-busy="true" aria-live="polite">
		{#each Array(rows) as _, i (i)}
			<Skeleton class="h-16 w-full" />
		{/each}
	</div>
{:else if showEmpty}
	{#if emptyContent}
		{@render emptyContent()}
	{:else}
		<EmptyState icon={emptyIcon} title={emptyTitle} description={emptyDescription} />
	{/if}
{:else}
	{@render children?.()}
{/if}
