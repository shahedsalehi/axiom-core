/**
 * Shared helpers for shadcn-svelte components.
 *
 * The installation docs show a `utils.ts` containing only `cn`. That is
 * incomplete: the generated components also import these types, and a missing
 * one shows up as `npm run check` failing with "has no exported member" across
 * dozens of files — 111 errors, in our case, which is a lot of noise for one
 * absent declaration. This is the full set they expect.
 */

export { cn } from 'cn';

/**
 * Props for a component that forwards a ref to its underlying element.
 */
export type WithElementRef<T, E extends HTMLElement = HTMLElement> = T & {
	ref?: E | null;
};

/**
 * Drops a `child` snippet prop, for components that render children themselves.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type WithoutChild<T> = T extends { child?: any } ? Omit<T, 'child'> : T;

/**
 * Drops a `children` snippet prop, for components that own their content.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type WithoutChildren<T> = T extends { children?: any } ? Omit<T, 'children'> : T;

/**
 * Drops both, which is what most layout primitives want.
 */
export type WithoutChildrenOrChild<T> = WithoutChildren<WithoutChild<T>>;
