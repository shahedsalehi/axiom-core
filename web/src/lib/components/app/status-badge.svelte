<script>
	/**
	 * StatusBadge — a badge whose colour states a MEANING, not a preference.
	 *
	 * Financial UIs are full of small status chips (filled / pending / rejected,
	 * long / flat / short, private / shared). Colouring them ad hoc makes the same
	 * concept look different on different pages, so the vocabulary is fixed here:
	 *
	 *   gain     green   — good, profitable, up, filled
	 *   loss     red     — bad, losing, down, rejected
	 *   warn     amber   — needs attention, partial, near-stop
	 *   info     blue    — neutral-but-notable, shared, informational
	 *   muted    grey    — inactive, flat, draft, archived
	 *
	 *   <StatusBadge tone="gain">Filled</StatusBadge>
	 */
	import { cn } from '$lib/utils.js';

	let { tone = 'muted', class: className = '', children, ...restProps } = $props();

	const tones = {
		gain: 'border-gain/30 bg-gain/12 text-gain',
		loss: 'border-loss/30 bg-loss/12 text-loss',
		warn: 'border-warn/30 bg-warn/12 text-warn',
		info: 'border-primary/30 bg-primary/12 text-primary',
		muted: 'border-border bg-muted text-muted-foreground'
	};

	const dot = {
		gain: 'bg-gain',
		loss: 'bg-loss',
		warn: 'bg-warn',
		info: 'bg-primary',
		muted: 'bg-muted-foreground'
	};
</script>

<span
	class={cn(
		'inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium whitespace-nowrap',
		tones[tone] ?? tones.muted,
		className
	)}
	{...restProps}
>
	<span class={cn('size-1.5 rounded-full', dot[tone] ?? dot.muted)}></span>
	{@render children?.()}
</span>
