import { defineConfig } from 'vite';
import { sveltekit } from '@sveltejs/kit/vite';
import tailwindcss from '@tailwindcss/vite';
import os from 'node:os';

export default defineConfig({
	plugins: [tailwindcss(), sveltekit()],
	server: {
		port: 5173,
		// Reachable on the LAN and over Tailscale, not just this machine.
		host: true,
		// Vite 6 checks the Host header (DNS-rebinding protection). IP addresses are
		// allowed by default, but a hostname — a Tailscale MagicDNS name (`*.ts.net`) or a
		// LAN `*.local` — is refused with "Blocked request" unless it is listed here.
		allowedHosts: ['.ts.net', '.local', os.hostname(), os.hostname().toLowerCase()],
		watch: {
			// Some editors and tooling write atomically through a sibling temp
			// file/dir (e.g. `.api.js.<pid>.<uuid>.tmpdir/api.js.tmp`) and then
			// rename it into place. On Windows the watcher can hit EBUSY on that
			// transient path and crash the whole dev server, so ignore it.
			ignored: ['**/*.tmpdir/**', '**/*.tmp', '**/.*.tmpdir/**']
		},
		proxy: {
			'/api': {
				target: 'http://127.0.0.1:8000',
				changeOrigin: true
			}
		}
	},
	build: {
		rollupOptions: {
			output: {
				// split the small markdown deps into their own chunk (echarts is
				// external to the adapter so it can't be manual-chunked here)
				manualChunks(id) {
					if (id.includes('node_modules/marked') || id.includes('node_modules/dompurify')) {
						return 'markdown';
					}
				}
			}
		}
	}
});
