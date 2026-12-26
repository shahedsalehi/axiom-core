<script>
	/**
	 * StatCard — the one way to show a headline number.
	 *
	 * Replaces the hand-rolled `.stat-card > .label / .value / .sub-label` markup
	 * that was repeated across pages. Numeric values use tabular figures so a
	 * column of changing numbers does not jitter.
	 *
	 * `tone` colours the VALUE by meaning (gain/loss), not by accident:
	 *   <StatCard label="P&L" value="+$1,240" tone="gain" />
	 */
	import { cn } from '$lib/utils.js';

	let {
		label,
		value,
		sub = '',
		detail = '',
		hint = '',
		tone = 'neutral', // neutral | gain | loss | warn | info
		class: className = '',
		...restProps
	} = $props();

	// `detail` is the name most callers already use (the economy cards); `sub` and
	// `hint` are the original aliases. Accepting all three stops a documented prop
	// from being silently dropped by the rest spread.
	const subtitle = $derived(sub || detail || hint);

	// Unknown tones fall back to the neutral class instead of `undefined`. StatusBadge
	// already does this; StatCard's bare lookup meant a `tone="info"` call (the app's
	// own semantic vocabulary) silently lost the colour it asked for.
	const tones = {
		neutral: '',
		gain: 'text-gain',
		loss: 'text-loss',
		warn: 'text-warn',
		info: 'text-info'
	};

	const toneClass = $derived(tones[tone] ?? tones.neutral);
</script>

<div class={cn('rounded-lg border bg-card p-4', className)} {...restProps}>
	<div class="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">{label}</div>
	<div class={cn('tnum mt-1 text-2xl font-semibold leading-tight', toneClass)}>
		{value}
	</div>
	{#if subtitle}
		<div class="mt-1 text-xs text-muted-foreground">{subtitle}</div>
	{/if}
</div>
