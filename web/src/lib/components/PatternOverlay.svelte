<script>
	import Chart from './Chart.svelte';
	import { buildPatternSeries } from '../patterns.js';

	/** @type {{ option: object, patterns?: object | null, dates?: string[], height?: string, loading?: boolean }} */
	let { option = {}, patterns = null, dates = [], height = '440px', loading = false } = $props();

	const merged = $derived(buildPatternSeries(option, patterns, dates));
</script>

<Chart option={merged} {height} {loading} />