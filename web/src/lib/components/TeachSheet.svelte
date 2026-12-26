<script>
	/** Teach sheet (P0-1): one-click correction filed as a tagged learning. */
	import SectionCard from '$lib/components/app/section-card.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Skeleton } from '$lib/components/ui/skeleton/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';

	let {
		open = false,
		sessionId = '',
		planId = '',
		presetSymbols = [],
		onSubmit = null,
		onClose = null
	} = $props();

	const ALL_TAGS = ['context', 'data', 'tool', 'visual', 'benchmark'];
	const selectClass = 'h-8 w-full rounded-lg border border-input bg-transparent px-2 text-sm';

	let text = $state('');
	let tags = $state([]);
	let severity = $state('med');
	let fileBenchmark = $state(false);
	let busy = $state(false);
	let err = $state('');

	let valid = $derived(text.trim().length >= 10);

	function toggleTag(t) {
		tags = tags.includes(t) ? tags.filter((x) => x !== t) : [...tags, t];
	}

	function close() {
		if (onClose) onClose();
	}

	async function submit() {
		err = '';
		if (!valid || busy) return;
		busy = true;
		try {
			const payload = {
				text: text.trim(),
				symbols: presetSymbols || [],
				tags,
				severity,
				source_session: sessionId || planId || '',
				file_benchmark: fileBenchmark
			};
			if (onSubmit) await onSubmit(payload);
			text = '';
			tags = [];
			severity = 'med';
			fileBenchmark = false;
			close();
		} catch (e) {
			err = e?.message || String(e);
		} finally {
			busy = false;
		}
	}
</script>

{#if open}
	<SectionCard
		title="Teach Axiom"
		description="Correct this report — saved as a tagged learning and surfaced in the next brief's memory."
	>
		<div class="grid gap-3">
			<div>
				<Label for="teach-text" class="mb-1">Correction (min 10 chars)</Label>
				<Textarea
					id="teach-text"
					rows={4}
					bind:value={text}
					placeholder="e.g. SPY fast windows below 15 overfit — prefer 20/60+"
				/>
			</div>
			<div>
				<div class="mb-1.5 text-[11.5px] font-semibold tracking-wider text-muted-foreground uppercase">
					Tags
				</div>
				<div role="group" aria-label="Tags" class="flex flex-wrap gap-2.5">
					{#each ALL_TAGS as t (t)}
						<div class="flex items-center gap-1.5">
							<Checkbox
								id="teach-tag-{t}"
								checked={tags.includes(t)}
								onCheckedChange={() => toggleTag(t)}
							/>
							<Label for="teach-tag-{t}" class="text-xs font-normal">{t}</Label>
						</div>
					{/each}
				</div>
			</div>
			<div>
				<Label for="teach-sev" class="mb-1">Severity</Label>
				<select id="teach-sev" bind:value={severity} class={selectClass}>
					<option value="low">low</option>
					<option value="med">med</option>
					<option value="high">high</option>
				</select>
			</div>
			<div class="flex items-center gap-2">
				<Checkbox id="teach-benchmark" bind:checked={fileBenchmark} />
				<Label for="teach-benchmark" class="text-xs font-normal">File as benchmark candidate</Label>
			</div>
			{#if err}
				<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
					{err}
				</div>
			{/if}
			<div class="flex justify-end gap-2">
				<Button variant="outline" size="sm" onclick={close}>Cancel</Button>
				<Button size="sm" onclick={submit} disabled={!valid || busy}>
					{#if busy}<Skeleton class="size-3 rounded-full" />{/if}
					Save teach
				</Button>
			</div>
		</div>
	</SectionCard>
{/if}
