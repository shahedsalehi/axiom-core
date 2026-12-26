<script>
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import { Badge } from '$lib/components/ui/badge/index.js';

	/** @type {{ trail: any, ticker?: string }} */
	let { trail = null, ticker = '' } = $props();

	/** Confidence → semantic StatusBadge tone (high is favourable, low is not). */
	function confTone(c) {
		const v = String(c || '').toUpperCase();
		if (v === 'HIGH') return 'gain';
		if (v === 'MED') return 'warn';
		if (v === 'LOW') return 'loss';
		return 'muted';
	}

	let displayTicker = $derived(trail?.ticker || ticker || '—');
	let newsSources = $derived(trail?.news_sources || []);
	let sentiment = $derived(trail?.sentiment || {});
	let backtest = $derived(trail?.backtest || {});
	let walkForward = $derived(trail?.walk_forward || {});
	let regimes = $derived(trail?.regimes || {});
	let confidence = $derived(trail?.confidence || '');
	let details = $derived(trail?.details || {});
	let isMissing = $derived(!trail);

	let sentimentChip = $derived(
		sentiment?.label ? `${sentiment.label}${sentiment.score != null ? ` ${sentiment.score}` : ''}` : ''
	);
	let sentimentValue = $derived(
		`${sentiment.score ?? '—'}${sentiment.label ? ` (${sentiment.label})` : ''}`
	);
	let hasSentiment = $derived(
		!!sentiment && (sentiment.score != null || !!sentiment.label || !!sentiment.provider)
	);

	/** The four tiles are deliberately dense — a full StatCard is too tall here. */
	const miniCard = 'p-2.5 [&_.tnum]:text-sm';
</script>

{#if isMissing}
	<div class="rounded-lg border border-loss/40 bg-loss/5 p-3">
		<div class="flex flex-wrap items-center gap-2">
			<b>{displayTicker}</b>
			<StatusBadge tone="loss">missing</StatusBadge>
			<span class="text-xs text-muted-foreground">No evidence trail found</span>
		</div>
		<div class="mt-1.5 text-xs text-muted-foreground">
			Add a news/sentiment scan (web_search + read_article + market_sentiment) and full mathematical
			validation (backtest + parameter_sweep + walk_forward + strategy_significance + hmm_regimes +
			monte_carlo), plus the economy tools when the thesis is macro-driven.
		</div>
	</div>
{:else}
	<div class="rounded-lg border bg-card p-3">
		<div class="mb-2.5 flex flex-wrap items-center gap-2">
			<b class="text-[13px]">{displayTicker}</b>
			{#if confidence}
				<StatusBadge tone={confTone(confidence)}>{confidence}</StatusBadge>
			{:else}
				<StatusBadge tone="muted">no confidence</StatusBadge>
			{/if}
			{#if sentimentChip}
				<StatusBadge tone="muted">{sentimentChip}</StatusBadge>
			{/if}
		</div>
		<div class="grid gap-3 sm:grid-cols-2">
			<div>
				<div class="mb-1.5 text-[11px] font-medium tracking-wider text-muted-foreground uppercase">
					News / Sentiment
				</div>
				{#if newsSources.length}
					<div class="mb-1.5 flex flex-wrap gap-1.5">
						{#each newsSources as src, i (i)}
							{#if src.startsWith('http')}
								<Badge
									href={src}
									target="_blank"
									rel="noopener"
									variant="outline"
									class="max-w-[220px] font-normal"
								>
									<span class="truncate">{src.replace(/^https?:\/\//, '').slice(0, 32)} ↗</span>
								</Badge>
							{:else}
								<Badge variant="outline" class="max-w-[220px] font-normal">
									<span class="truncate">{src}</span>
								</Badge>
							{/if}
						{/each}
					</div>
				{:else}
					<div class="mb-1.5 text-xs text-muted-foreground">No news sources listed</div>
				{/if}
				{#if hasSentiment}
					<div class="text-xs text-muted-foreground">
						Sentiment: <b class="text-foreground">{sentimentValue}</b>
						{#if sentiment.provider && sentiment.provider !== 'unknown'}
							<span class="text-[11px]">from {sentiment.provider}</span>
						{/if}
					</div>
				{/if}
			</div>
			<div>
				<div class="mb-1.5 text-[11px] font-medium tracking-wider text-muted-foreground uppercase">
					Math Validation
				</div>
				<div class="grid grid-cols-[repeat(auto-fit,minmax(90px,1fr))] gap-2">
					<StatCard
						class={miniCard}
						label="Sharpe"
						value={backtest.sharpe ?? '—'}
						sub={`${backtest.strategy || '—'}${backtest.period ? ` · ${backtest.period}` : ''}`}
					/>
					<StatCard
						class={miniCard}
						label="MaxDD"
						value={backtest.max_drawdown ?? '—'}
						sub={`Win ${backtest.win_rate ?? '—'}%`}
					/>
					<StatCard
						class={miniCard}
						label="OOS Sharpe"
						value={walkForward.oos_sharpe ?? '—'}
						sub={`consistency ${walkForward.consistency ?? '—'}`}
					/>
					<StatCard
						class={miniCard}
						label="Regimes"
						value={`${regimes.bull ?? '—'}% bull · ${regimes.bear ?? '—'}% bear`}
						sub={regimes.neutral != null ? `${regimes.neutral}% neutral` : ''}
					/>
				</div>
			</div>
		</div>
		{#if details && Object.keys(details).length}
			<div class="mt-2 space-y-1">
				{#each Object.entries(details) as [key, value] (key)}
					<div class="text-xs text-muted-foreground">
						<b class="capitalize text-foreground">{key.replace(/_/g, ' ')}:</b>
						{value}
					</div>
				{/each}
			</div>
		{/if}
		{#if trail.inline_refs && trail.inline_refs.length}
			<div class="mt-2 flex flex-wrap gap-1.5">
				{#each trail.inline_refs as r (r)}<StatusBadge tone="muted" class="text-[10px]">{r}</StatusBadge>{/each}
			</div>
		{/if}
	</div>
{/if}
