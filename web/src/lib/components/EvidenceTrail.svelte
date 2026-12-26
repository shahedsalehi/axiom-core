<script>
	import { fmtNum } from '$lib/format';
	import { cn } from '$lib/utils.js';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import { Badge } from '$lib/components/ui/badge/index.js';

	/** @type {{ evidence?: object, sessionHref?: string }} payload from /api/agent/sessions/{id}/evidence or /api/plans/{pid}/evidence */
	let { evidence = null, sessionHref = '' } = $props();

	let openSteps = $state(new Set());

	function toggleStep(sid) {
		if (openSteps.has(sid)) openSteps.delete(sid);
		else openSteps.add(sid);
		openSteps = new Set(openSteps);
	}
</script>

{#if evidence && (evidence.steps.length || evidence.ideas.length)}
	<div class="flex flex-col gap-1.5">
		{#if evidence.ideas.length}
			<div class="flex flex-col gap-1.5">
				{#each evidence.ideas as idea (idea.idea_id)}
					<div class="flex flex-wrap items-center gap-2 rounded-lg border bg-card px-3 py-2 text-[12.5px]">
						<code class="font-mono text-[11px] text-info">{idea.idea_id}</code>
						<b class="font-semibold">{idea.symbol || '—'}</b>
						{#if idea.side}<StatusBadge tone="muted">{idea.side}</StatusBadge>{/if}
						<span class="flex flex-wrap gap-1">
							{#each idea.evidence as l (l.step_id + '|' + (l.source_url || ''))}
								{#if l.source_url}
									<Badge href={l.source_url} target="_blank" rel="noopener" variant="outline" class="font-normal">
										{l.tool || 'source'} ↗
									</Badge>
								{:else if sessionHref}
									<Badge href={sessionHref} variant="outline" class="font-normal">
										{l.tool || 'step'} {l.step_id}
									</Badge>
								{:else}
									<StatusBadge tone="muted">{l.tool || 'step'} {l.step_id}</StatusBadge>
								{/if}
							{/each}
						</span>
					</div>
				{/each}
			</div>
		{/if}
		{#each evidence.steps as st (st.step_id)}
			<div
				class={cn(
					'rounded-lg border bg-card text-[12.5px] transition-colors',
					openSteps.has(st.step_id) ? 'border-primary/40' : 'hover:border-primary/60'
				)}
			>
				<button type="button" class="w-full px-3 py-2 text-left" onclick={() => toggleStep(st.step_id)}>
					<div class="flex flex-wrap items-center gap-2">
						<code class="font-mono text-[11px] text-info">{st.step_id}</code>
						<StatusBadge tone="info">{st.tool}</StatusBadge>
						{#if st.ok}<StatusBadge tone="gain">OK</StatusBadge>{:else}<StatusBadge tone="loss">ERROR</StatusBadge>{/if}
						{#if st.duration_s != null}
							<span class="text-[11px] text-muted-foreground">{fmtNum(st.duration_s)}s</span>
						{/if}
						<span class="ml-auto text-[11px] text-muted-foreground">
							{openSteps.has(st.step_id) ? '▾ hide result' : '▸ result'}
						</span>
					</div>
					{#if st.args_summary}
						<div class="mt-1 text-[11.5px] break-words text-muted-foreground">{st.args_summary}</div>
					{/if}
					{#if openSteps.has(st.step_id)}
						{@const result = st.result_summary || '(no result summary)'}
						<pre
							class="mt-1.5 max-h-60 overflow-auto rounded-md bg-muted p-2 font-mono text-[11px] whitespace-pre-wrap break-words text-muted-foreground">{result}</pre>
					{/if}
				</button>
				{#if (st.sources || []).length}
					<div class="flex flex-wrap gap-2.5 px-3 pb-2">
						{#each st.sources as u, i (i)}
							<a
								href={u}
								target="_blank"
								rel="noopener"
								class="text-[11.5px] break-all text-info hover:underline">{u.replace(/^https?:\/\//, '')}</a
							>
						{/each}
					</div>
				{/if}
			</div>
		{/each}
	</div>
{/if}
