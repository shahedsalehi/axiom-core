<script>
	/**
	 * Change password — the forced-password-change screen.
	 *
	 * Like login this is a standalone-feeling screen: a single centred Card, no
	 * PageHeader. It still renders inside the app shell. Behaviour (the forced
	 * banner, the `next` param, the local validation rules and the redirect after
	 * success) is unchanged from the pre-redesign version.
	 */
	import { page } from '$app/state';
	import { goto, invalidateAll } from '$app/navigation';
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import { auth, getMe } from '$lib/auth.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '$lib/components/ui/card/index.js';
	import Alert from '$lib/components/ui/alert/alert.svelte';
	import AlertDescription from '$lib/components/ui/alert/alert-description.svelte';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import TriangleAlertIcon from '@lucide/svelte/icons/triangle-alert';
	import CircleCheckIcon from '@lucide/svelte/icons/circle-check';
	import KeyRoundIcon from '@lucide/svelte/icons/key-round';

	/** Minimum accepted by the backend (`MIN_PASSWORD_LENGTH`); confirm locally. */
	const MIN_LENGTH = 8;

	let currentPassword = $state('');
	let newPassword = $state('');
	let confirmPassword = $state('');
	let error = $state('');
	let info = $state('');
	let saving = $state(false);
	let forced = $state(false);

	let authVal = $state({ enabled: false, authenticated: false, user: null, must_change_password: false });
	const unsub = auth.subscribe((v) => (authVal = v));

	const nextParam = $derived(page.url.searchParams.get('next') || '/');

	onMount(() => {
		forced = !!page.url.searchParams.get('forced') || !!authVal.must_change_password;
		// Re-probe: the gate may have bounced us here straight after login.
		getMe()
			.then((me) => {
				if (me?.must_change_password) forced = true;
			})
			.catch(() => {});
		return () => unsub();
	});

	async function handleSubmit(e) {
		e.preventDefault();
		if (saving) return;
		error = '';
		info = '';
		if (!currentPassword) {
			error = 'Enter your current password.';
			return;
		}
		if (newPassword.length < MIN_LENGTH) {
			error = `The new password must be at least ${MIN_LENGTH} characters.`;
			return;
		}
		if (newPassword !== confirmPassword) {
			error = 'The new passwords do not match.';
			return;
		}
		if (newPassword === currentPassword) {
			error = 'The new password must be different from the current one.';
			return;
		}
		saving = true;
		try {
			await api.changePassword(currentPassword, newPassword);
			info = 'Password updated.';
			currentPassword = '';
			newPassword = '';
			confirmPassword = '';
			await getMe();
			await invalidateAll();
			const dest = nextParam.startsWith('/password') ? '/' : nextParam;
			await goto(dest, { replaceState: true });
		} catch (err) {
			error = err?.message || 'Password change failed';
		} finally {
			saving = false;
		}
	}

	async function handleCancel() {
		await goto(nextParam.startsWith('/password') ? '/' : nextParam, { replaceState: true });
	}
</script>

<svelte:head>
	<title>Change password — Axiom Research Desk</title>
</svelte:head>

<div class="flex min-h-[60vh] items-center justify-center py-10">
	<Card class="w-full max-w-md">
		<CardHeader>
			<div class="flex items-center gap-3">
				<span
					class="inline-flex size-9 shrink-0 items-center justify-center rounded-lg bg-primary text-sm font-extrabold text-primary-foreground"
					aria-hidden="true">AX</span
				>
				<div class="min-w-0">
					<CardTitle>Change password</CardTitle>
					<CardDescription>
						{#if authVal.user}
							Signed in as <span class="font-medium text-foreground">{authVal.user}</span>
						{:else}
							Choose a new password
						{/if}
					</CardDescription>
				</div>
			</div>
		</CardHeader>

		<CardContent>
			<form onsubmit={handleSubmit} class="space-y-4" autocomplete="off">
				{#if forced}
					<Alert class="border-warn/40 text-warn">
						<KeyRoundIcon aria-hidden="true" />
						<AlertDescription class="text-warn/90">
							You are signed in with a one-time password. Choose your own password to continue — the
							rest of the app stays locked until you do.
						</AlertDescription>
					</Alert>
				{/if}

				{#if error}
					<Alert variant="destructive">
						<TriangleAlertIcon aria-hidden="true" />
						<AlertDescription>{error}</AlertDescription>
					</Alert>
				{/if}

				{#if info}
					<Alert class="border-gain/40 text-gain">
						<CircleCheckIcon aria-hidden="true" />
						<AlertDescription class="text-gain/90">{info}</AlertDescription>
					</Alert>
				{/if}

				<div class="space-y-1.5">
					<Label for="pw-current">Current password</Label>
					<Input
						id="pw-current"
						type="password"
						autocomplete="current-password"
						bind:value={currentPassword}
						placeholder="Current password"
						disabled={saving}
						required
					/>
				</div>

				<div class="space-y-1.5">
					<Label for="pw-new">New password</Label>
					<Input
						id="pw-new"
						type="password"
						autocomplete="new-password"
						bind:value={newPassword}
						placeholder="At least {MIN_LENGTH} characters"
						disabled={saving}
						required
					/>
				</div>

				<div class="space-y-1.5">
					<Label for="pw-confirm">Confirm new password</Label>
					<Input
						id="pw-confirm"
						type="password"
						autocomplete="new-password"
						bind:value={confirmPassword}
						placeholder="Repeat the new password"
						disabled={saving}
						required
					/>
				</div>

				<div class="flex flex-col gap-2 sm:flex-row">
					<Button type="submit" size="lg" class="flex-1" disabled={saving}>
						{#if saving}
							<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
							Saving…
						{:else}
							Update password
						{/if}
					</Button>
					<Button type="button" variant="secondary" size="lg" onclick={handleCancel} disabled={saving}>
						Cancel
					</Button>
				</div>
			</form>
		</CardContent>
	</Card>
</div>
