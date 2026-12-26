<script>
	/**
	 * Login — a standalone-feeling auth screen.
	 *
	 * It still renders inside the app shell, so there is no PageHeader: a single
	 * Card centred in the content area IS the page. All behaviour (the `next`
	 * param, the must-change-password bounce, the 401 message normalisation) is
	 * unchanged from the pre-redesign version.
	 */
	import { page } from '$app/state';
	import { goto } from '$app/navigation';
	import { invalidateAll } from '$app/navigation';
	import { onMount } from 'svelte';
	import { auth, getMe, login } from '$lib/auth.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '$lib/components/ui/card/index.js';
	import Alert from '$lib/components/ui/alert/alert.svelte';
	import AlertDescription from '$lib/components/ui/alert/alert-description.svelte';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import TriangleAlertIcon from '@lucide/svelte/icons/triangle-alert';

	let username = $state('');
	let password = $state('');
	let error = $state('');
	let loading = $state(false);

	const nextParam = $derived(page.url.searchParams.get('next') || '/');

	// If already authenticated and auth enabled, bounce to next
	let authVal = $state({ enabled: false, authenticated: false, user: null });
	const unsub = auth.subscribe((v) => (authVal = v));

	onMount(() => {
		// probe in case layout hasn't yet
		getMe().catch(() => {});
		return () => unsub();
	});

	async function handleSubmit(e) {
		e.preventDefault();
		if (loading) return;
		error = '';
		if (!username.trim() || !password) {
			error = 'Username and password are required.';
			return;
		}
		loading = true;
		try {
			const body = await login(username.trim(), password);
			const me = await getMe();
			await invalidateAll();
			// A one-time password must be replaced before anything else works (every
			// other /api call answers 403 password_change_required).
			if (me?.must_change_password || body?.must_change_password) {
				const dest = nextParam && nextParam !== '/' ? `&next=${encodeURIComponent(nextParam)}` : '';
				await goto(`/password?forced=1${dest}`, { replaceState: true });
				return;
			}
			const dest = nextParam || '/';
			// guard: don't redirect to login itself
			const safeDest = dest.startsWith('/login') ? '/' : dest;
			await goto(safeDest, { replaceState: true });
		} catch (err) {
			const msg = err?.message || 'Login failed';
			if (err?.status === 401 || /401|invalid credentials|unauthorized/i.test(msg)) {
				error = 'Invalid credentials';
			} else {
				error = msg;
			}
		} finally {
			loading = false;
		}
	}
</script>

<svelte:head>
	<title>Login — Axiom Research Desk</title>
</svelte:head>

<div class="flex min-h-[60vh] items-center justify-center py-10">
	<Card class="w-full max-w-sm">
		<CardHeader>
			<div class="flex items-center gap-3">
				<span
					class="inline-flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary text-sm font-extrabold text-primary-foreground"
					aria-hidden="true">AX</span
				>
				<div class="min-w-0">
					<CardTitle>Axiom Research Desk</CardTitle>
					<CardDescription>Sign in to continue</CardDescription>
				</div>
			</div>
		</CardHeader>

		<CardContent>
			<form onsubmit={handleSubmit} class="space-y-4" autocomplete="on">
				{#if error}
					<Alert variant="destructive">
						<TriangleAlertIcon aria-hidden="true" />
						<AlertDescription>{error}</AlertDescription>
					</Alert>
				{/if}

				<div class="space-y-1.5">
					<Label for="login-username">Username</Label>
					<Input
						id="login-username"
						type="text"
						autocomplete="username"
						bind:value={username}
						placeholder="Username"
						disabled={loading}
						required
					/>
				</div>

				<div class="space-y-1.5">
					<Label for="login-password">Password</Label>
					<Input
						id="login-password"
						type="password"
						autocomplete="current-password"
						bind:value={password}
						placeholder="Password"
						disabled={loading}
						required
					/>
				</div>

				<Button type="submit" class="w-full" size="lg" disabled={loading}>
					{#if loading}
						<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
						Signing in…
					{:else}
						Sign in
					{/if}
				</Button>
			</form>
		</CardContent>
	</Card>
</div>
