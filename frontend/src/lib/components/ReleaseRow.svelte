<script lang="ts">
	import Icon from './Icon.svelte';
	import { formatBytes } from '$lib/format';
	import { auth } from '$lib/stores/auth.svelte';
	import type { IndexerResult } from '$lib/types/requests';

	interface Props {
		result: IndexerResult;
		/** The relevance threshold in force, used only to phrase the explanation. */
		minRelevance?: number;
		grabbing?: boolean;
		grabbed?: boolean;
		ongrab?: () => void;
	}

	let { result, minRelevance, grabbing = false, grabbed = false, ongrab }: Props = $props();

	const FORMAT_RE = /\b(mp3|m4b|m4a|flac|opus|ogg|aac|epub|mobi|azw3?|pdf)\b/i;

	const format = $derived(result.title?.match(FORMAT_RE)?.[1].toUpperCase() ?? '');

	/* Three states, not two, and the middle one is the reason this replaced the old
	 * score colouring. Green no longer means "scored well" — it means auto-search
	 * would actually have taken this release. A series pack matching the title
	 * exactly used to show a green 95% beside a button that auto-search would never
	 * have pressed, which made the whole score look like it was lying. */
	const verdict = $derived.by(() => {
		if (result.rejected_because) {
			return { tone: 'bad', why: `Auto-search skips this: ${result.rejected_because}` };
		}
		if (result.would_auto_grab) {
			return { tone: 'good', why: 'Auto-search would take this release' };
		}
		const threshold = minRelevance != null ? ` (needs ${minRelevance}%)` : '';
		return { tone: 'mid', why: `Too low a relevance match for auto-search${threshold}` };
	});

	/* Some indexers state the author and title of what they are offering, rather
	 * than leaving it to be guessed from the filename. Where they do, that is
	 * both the more trustworthy identification and the thing the relevance number
	 * was actually computed from, so it is worth showing and worth saying so. */
	const identified = $derived(
		result.book_title?.trim()
			? [result.book_title.trim(), result.book_author?.trim()].filter(Boolean).join(' — ')
			: ''
	);

	const scoreTitle = $derived(
		identified
			? `${verdict.why}. Matched against the title and author the indexer supplied, not the release name.`
			: verdict.why
	);

	const age = $derived.by(() => {
		const days = result.age;
		if (days == null) return null;
		if (days === 0) return 'today';
		if (days < 365) return `${days}d`;
		return `${Math.floor(days / 365)}y`;
	});
</script>

<div class="result" class:rejected={!!result.rejected_because}>
	{#if result.info_url}
		<a class="title" href={result.info_url} target="_blank" rel="noreferrer">
			{result.title || '—'}
		</a>
	{:else}
		<div class="title">{result.title || '—'}</div>
	{/if}

	{#if identified}
		<p class="identified" title="The indexer's own metadata for this release">
			<span class="label">Indexer says</span>
			{identified}
		</p>
	{/if}

	<div class="meta">
		<div class="info">
			{#if format}<span class="tag">{format}</span>{/if}
			<span>{result.protocol === 'torrent' ? 'Torrent' : 'Usenet'}</span>
			<span>{formatBytes(result.size)}</span>
			{#if result.seeders != null}<span>{result.seeders}S</span>{/if}
			{#if age}<span class="dim">{age}</span>{/if}
			<span>{result.indexer || '—'}</span>
			{#if result.score != null}
				<span class="score {verdict.tone}" title={scoreTitle}>
					{result.score}%{#if identified}<span class="exact" aria-hidden="true">*</span>{/if}
				</span>
			{/if}
		</div>

		<!--
			v1 called querySelector('.prowlarr-dl-btn').onclick unconditionally while
			only rendering the button for admins, so a non-admin reaching this code
			threw and killed the whole result list. Guarded properly here.
		-->
		{#if auth.isAdmin}
			<button
				type="button"
				class="grab"
				class:done={grabbed}
				disabled={grabbing || grabbed}
				onclick={() => ongrab?.()}
			>
				{#if grabbing}
					<Icon name="spinner" size={14} />
				{:else if grabbed}
					Sent
				{:else}
					Download
				{/if}
			</button>
		{/if}
	</div>

	{#if result.rejected_because}
		<!-- Spelled out rather than left in a tooltip. "This looks fine, why wasn't
		     it grabbed?" is the question the whole list exists to answer, and a
		     title attribute is invisible on touch. -->
		<p class="reason">Auto-search skips this: {result.rejected_because}</p>
	{/if}
</div>

<style>
	.result {
		border: 1px solid var(--border);
		border-radius: var(--radius);
		padding: 0.5rem 0.65rem;
	}

	.result.rejected {
		border-left: 3px solid var(--yellow);
	}

	.title {
		display: block;
		font-size: 0.85rem;
		word-break: break-word;
	}

	.meta {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.5rem;
		margin-top: 0.35rem;
	}

	.info {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 0.4rem;
		font-size: 0.78rem;
		color: var(--text);
	}

	.tag {
		background: var(--surface2);
		border-radius: 999px;
		padding: 0.1rem 0.4rem;
		font-size: 0.72rem;
	}

	.dim {
		color: var(--text-dim);
	}

	.identified {
		margin: 0.25rem 0 0;
		font-size: 0.78rem;
		color: var(--text-dim);
		word-break: break-word;
	}

	.identified .label {
		background: var(--surface2);
		border-radius: 999px;
		padding: 0.1rem 0.4rem;
		margin-right: 0.3rem;
		font-size: 0.72rem;
	}

	.score {
		font-weight: 600;
	}

	/* Marks a relevance figure that came from the indexer's own metadata rather
	   than from parsing the release name. The tooltip and the line above both
	   explain it; this only has to be noticeable. */
	.score .exact {
		margin-left: 0.1rem;
	}

	.score.good {
		color: var(--green);
	}

	.score.mid {
		color: var(--yellow);
	}

	.score.bad {
		color: var(--red);
	}

	.reason {
		margin: 0.4rem 0 0;
		font-size: 0.75rem;
		color: var(--text-dim);
	}

	.grab {
		flex-shrink: 0;
		padding: 0.2rem 0.6rem;
		font-size: 0.8rem;
		background: var(--accent);
		color: #fff;
		border: none;
		border-radius: var(--radius);
	}

	.grab.done {
		background: var(--green);
	}

	.grab:disabled {
		opacity: 0.7;
	}
</style>
