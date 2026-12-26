import assert from 'node:assert';
import { computePositionSize } from './sizing.js';

let passed = 0;
let failed = 0;

function test(name, fn) {
	try {
		fn();
		passed++;
		console.log(`  ✓ ${name}`);
	} catch (e) {
		failed++;
		console.error(`  ✗ ${name}`);
		console.error(`    ${e.message}`);
	}
}

test('computes long stock sizing with target', () => {
	const r = computePositionSize({ entry: 100, stop: 98, target: 106, riskAmount: 1000 });
	assert.strictEqual(r.riskPerShare, 2);
	assert.strictEqual(r.qty, 500);
	assert.strictEqual(r.positionValue, 50000);
	assert.strictEqual(r.maxLoss, 1000);
	assert.strictEqual(r.potentialGain, 3000);
	assert.strictEqual(r.rMultiple, 3);
});

test('floors qty to whole shares', () => {
	const r = computePositionSize({ entry: 50, stop: 48.5, target: 55, riskAmount: 1000 });
	// riskPerShare = 1.5, qty = floor(1000/1.5) = 666
	assert.strictEqual(r.qty, 666);
	assert(r.maxLoss <= 1000);
});

test('handles short-side inputs', () => {
	const r = computePositionSize({ entry: 100, stop: 102, target: 94, riskAmount: 1000 });
	assert.strictEqual(r.riskPerShare, 2);
	assert.strictEqual(r.qty, 500);
	assert.strictEqual(r.positionValue, 50000);
});

test('returns nulls when stop is missing', () => {
	const r = computePositionSize({ entry: 100, stop: null, target: 110, riskAmount: 1000 });
	assert.strictEqual(r.riskPerShare, null);
	assert.strictEqual(r.qty, null);
});

test('returns nulls when entry equals stop (divide-by-zero guard)', () => {
	const r = computePositionSize({ entry: 100, stop: 100, target: 110, riskAmount: 1000 });
	assert.strictEqual(r.riskPerShare, 0);
	assert.strictEqual(r.qty, null);
	assert.strictEqual(r.rMultiple, null);
});

test('handles missing target gracefully', () => {
	const r = computePositionSize({ entry: 100, stop: 98, riskAmount: 1000 });
	assert.strictEqual(r.qty, 500);
	assert.strictEqual(r.potentialGain, null);
	assert.strictEqual(r.rMultiple, null);
});

test('ignores non-positive risk amount', () => {
	const r = computePositionSize({ entry: 100, stop: 98, target: 110, riskAmount: 0 });
	assert.strictEqual(r.qty, null);
});

test('prices an option by premium x 100, not the stop distance', () => {
	const r = computePositionSize({
		entry: 5.2,
		stop: 2.0,
		target: 8.0,
		riskAmount: 1000,
		multiplier: 100
	});
	// the premium is the max loss: 5.20 x 100 = $520 per contract
	assert.strictEqual(r.riskPerShare, 520);
	assert.strictEqual(r.qty, 1);
	assert.strictEqual(r.positionValue, 520);
	assert.strictEqual(r.maxLoss, 520);
});

console.log(`\n${passed} passed, ${failed} failed`);
if (failed > 0) process.exit(1);
