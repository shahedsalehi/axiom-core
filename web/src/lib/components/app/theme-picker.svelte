<script>
	/**
	 * ThemePicker — mode (light / dark / system) and base colour, like the
	 * shadcn-svelte site's customizer.
	 *
	 * Owns both storage keys and is the only place (besides app.html's pre-paint
	 * script, which must stay in sync) that writes them:
	 *   axiom-theme → 'light' | 'dark' | 'system'
	 *   axiom-base  → 'neutral' | 'slate' | 'gray' | 'zinc' | 'stone'
	 *
	 * `neutral` is shadcn's default, so it is represented by the ABSENCE of the
	 * data-base attribute rather than data-base="neutral".
	 *
	 * Colours themselves live in src/themes.css — this only chooses between them.
	 */
	import * as DropdownMenu from '$lib/components/ui/dropdown-menu/index.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import Sun from '@lucide/svelte/icons/sun';
	import Moon from '@lucide/svelte/icons/moon';
	import Monitor from '@lucide/svelte/icons/monitor';
	import Palette from '@lucide/svelte/icons/palette';
	import Check from '@lucide/svelte/icons/check';
	import { onMount } from 'svelte';

	const MODES = [
		{ id: 'light', label: 'Light', icon: Sun },
		{ id: 'dark', label: 'Dark', icon: Moon },
		{ id: 'system', label: 'System', icon: Monitor }
	];

	// The five palettes shadcn-svelte ships. Keep in sync with themes.css.
	const BASES = [
		{ id: 'neutral', label: 'Neutral' },
		{ id: 'slate', label: 'Slate' },
		{ id: 'gray', label: 'Gray' },
		{ id: 'zinc', label: 'Zinc' },
		{ id: 'stone', label: 'Stone' }
	];

	let mode = $state('dark');
	let base = $state('neutral');

	function prefersDark() {
		return (
			typeof window !== 'undefined' &&
			window.matchMedia('(prefers-color-scheme: dark)').matches
		);
	}

	function apply() {
		const dark = mode === 'system' ? prefersDark() : mode === 'dark';
		document.documentElement.classList.toggle('dark', dark);
		if (base === 'neutral') document.documentElement.removeAttribute('data-base');
		else document.documentElement.setAttribute('data-base', base);
	}

	function setMode(m) {
		mode = m;
		localStorage.setItem('axiom-theme', m);
		apply();
	}

	function setBase(b) {
		base = b;
		localStorage.setItem('axiom-base', b);
		apply();
	}

	onMount(() => {
		mode = localStorage.getItem('axiom-theme') || 'dark';
		base = localStorage.getItem('axiom-base') || 'neutral';
		apply();

		// In system mode, follow the OS if it changes while the app is open.
		const mq = window.matchMedia('(prefers-color-scheme: dark)');
		const onChange = () => {
			if (mode === 'system') apply();
		};
		mq.addEventListener('change', onChange);
		return () => mq.removeEventListener('change', onChange);
	});

	const current = $derived(MODES.find((m) => m.id === mode) ?? MODES[1]);
</script>

<DropdownMenu.Root>
	<DropdownMenu.Trigger>
		{#snippet child({ props })}
			<Button {...props} variant="ghost" size="icon" aria-label="Theme and colour">
				<current.icon class="size-4" />
			</Button>
		{/snippet}
	</DropdownMenu.Trigger>
	<DropdownMenu.Content align="end" class="w-44">
		<DropdownMenu.Label>Appearance</DropdownMenu.Label>
		{#each MODES as m (m.id)}
			<DropdownMenu.Item onclick={() => setMode(m.id)}>
				<m.icon class="size-4" />
				{m.label}
				{#if mode === m.id}
					<Check class="ml-auto size-4" />
				{/if}
			</DropdownMenu.Item>
		{/each}
		<DropdownMenu.Separator />
		<DropdownMenu.Label>Base colour</DropdownMenu.Label>
		{#each BASES as b (b.id)}
			<DropdownMenu.Item onclick={() => setBase(b.id)}>
				<Palette class="size-4" />
				{b.label}
				{#if base === b.id}
					<Check class="ml-auto size-4" />
				{/if}
			</DropdownMenu.Item>
		{/each}
	</DropdownMenu.Content>
</DropdownMenu.Root>
