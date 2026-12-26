<script>
	import * as echarts from 'echarts';
	import { onMount, onDestroy } from 'svelte';
	import { cssVar } from '$lib/chart-theme.js';

	/** @type {{ option: object, height?: string, loading?: boolean, key?: any }} */
	export let option = {};
	export let height = '320px';
	export let loading = false;
	export let key = undefined;

	export function getChart() {
		return chart;
	}

	let el;
	let chart;
	let ro;
	let io;
	let windowResize;
	let themeObserver;

	/**
	 * Loading-mask colour, derived from the theme instead of a hardcoded dark
	 * value: the old mask was always `rgba(10,14,20,.7)`, which looked wrong in
	 * light mode. Falls back to the previous value if the token is unreadable.
	 */
	function maskColor() {
		const bg = cssVar('--background', '#0a0e14');
		// ECharts wants a concrete colour string for canvas; append ~70% alpha to
		// a 6-digit hex when we can, otherwise use the old constant.
		return /^#[0-9a-f]{6}$/i.test(bg) ? `${bg}b3` : 'rgba(10,14,20,0.7)';
	}

	/** True when the OS asks for reduced motion (ECharts animates on canvas, so the
	 *  CSS media query in app.css cannot reach it). Read per apply, not at module
	 *  load: the setting can change while the tab is open. */
	function reducedMotion() {
		return (
			typeof window !== 'undefined' &&
			typeof window.matchMedia === 'function' &&
			window.matchMedia('(prefers-reduced-motion: reduce)').matches
		);
	}

	// `key` is deliberately ignored: it is a cache-buster, passed only so the reactive
	// statement below registers it as a dependency (a new key must re-apply, even when
	// the option object is unchanged after a theme switch).
	function apply(opts = option, isLoading = loading, _key = undefined) {
		if (!chart) return;
		if (isLoading) chart.showLoading('default', { maskColor: maskColor() });
		else chart.hideLoading();
		const merged = opts && typeof opts === 'object' ? { ...opts } : {};
		if (reducedMotion()) merged.animation = false;
		chart.setOption(merged, { notMerge: true });
	}

	function init() {
		if (!el || chart) return;
		// A null theme + transparent background so the card surface shows through
		// and colours come from chart-theme.js rather than ECharts' defaults.
		chart = echarts.init(el, null, { renderer: 'canvas' });
		chart.setOption({ backgroundColor: 'transparent' });
		apply();
	}

	function resizeChart() {
		chart?.resize();
	}

	function dispose() {
		ro?.disconnect();
		io?.disconnect();
		themeObserver?.disconnect();
		if (windowResize) window.removeEventListener('resize', windowResize);
	}

	onMount(() => {
		init();

		if (typeof ResizeObserver !== 'undefined') {
			ro = new ResizeObserver((entries) => {
				const { width, height } = entries[0].contentRect;
				if (width > 0 && height > 0) resizeChart();
			});
			ro.observe(el);
		} else {
			windowResize = () => resizeChart();
			window.addEventListener('resize', windowResize);
		}

		if (typeof IntersectionObserver !== 'undefined') {
			io = new IntersectionObserver((entries) => {
				if (entries[0].isIntersecting) {
					init();
					// Defer to the next paint so the container has a real size.
					requestAnimationFrame(resizeChart);
				}
			});
			io.observe(el);
		}

		// Theme changes toggle `class="dark"` on <html>. Chart colours are read
		// from CSS tokens when an option is built, so the existing option holds
		// the OLD theme's colours — re-apply it to pick up the new ones. Without
		// this, charts keep dark axes and tooltips after switching to light.
		if (typeof MutationObserver !== 'undefined') {
			themeObserver = new MutationObserver(() => apply());
			themeObserver.observe(document.documentElement, {
				attributes: true,
				attributeFilter: ['class', 'data-theme', 'data-base']
			});
		}

		return dispose;
	});

	onDestroy(() => {
		dispose();
		chart?.dispose();
		chart = null;
	});

	// Svelte determines a reactive statement's dependencies from the references IN
	// THE STATEMENT, not from what a called function reads. `$: if (chart) apply()`
	// therefore tracked only `chart` (which never changes after init), and the
	// separate `key`-gated statement below only re-rendered when a caller happened to
	// pass `key`. Charts rendered without `key` — the dashboard, /portfolio, /runs,
	// /data, the drawdown/history panels and the heatmap — never repainted when their
	// option changed, so "load data" appeared to do nothing. Passing option/loading (and
	// key, which pages use to force a re-apply after a theme change) as arguments makes
	// every one of them a real dependency.
	$: if (chart) apply(option, loading, key);

	// `key` is a cache-buster, not data: a change forces one re-apply. Keeping it in the
	// statement above means this block no longer needs its own setOption call.
</script>

<div bind:this={el} class="chart-root" style="width:100%;height:{height}"></div>

<style>
	.chart-root {
		display: block;
		width: 100%;
	}
</style>
