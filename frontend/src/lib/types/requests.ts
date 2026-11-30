import type { FormatType } from './library';

/** POST /api/requests — `skipped` means an equivalent request already existed. */
export interface CreateRequestResult {
	id: string;
	skipped?: boolean;
}

/** One Prowlarr result from POST /api/requests/{id}/search-indexers */
export interface IndexerResult {
	title?: string | null;
	protocol?: 'torrent' | 'usenet' | string | null;
	indexer?: string | null;
	size?: number | null;
	seeders?: number | null;
	/** Age in days. */
	age?: number | null;
	/** The title the indexer itself gave for this book, where it gave one. Only
	 *  indexers advertising book search do; it is absent for the rest, which is
	 *  why it is optional rather than a guarantee. When present, this is what the
	 *  relevance score was computed from, instead of parsing the release name. */
	book_title?: string | null;
	/** The author the indexer itself gave. May list several for a co-authored
	 *  book, exactly as the indexer wrote it. */
	book_author?: string | null;
	/** Relevance percentage: how well the release matches the book asked for —
	 *  compared against book_title/book_author where the indexer supplied them,
	 *  and against the release name otherwise. On its own it does NOT decide
	 *  whether auto-search would take the release — see would_auto_grab. */
	score?: number | null;
	info_url?: string | null;
	download_url?: string | null;
	guid?: string | null;
	/** Why auto-search would refuse this release, phrased for a person, or null if
	 *  nothing disqualifies it. Comes from the same function auto-search filters
	 *  with, so it cannot disagree with the behaviour. */
	rejected_because?: string | null;
	/** True only when nothing disqualifies the release AND it clears the relevance
	 *  threshold. A release can score 95 and still be unusable (a series pack, a
	 *  disallowed format), which is what the old score-only colouring got wrong. */
	would_auto_grab?: boolean;
}

export interface SearchIndexersResult {
	results?: IndexerResult[];
	error?: string | null;
	/** The thresholds in force, so the UI explains the real settings rather than
	 *  hardcoded guesses at them. */
	min_relevance?: number;
	min_seeders?: number;
	allowed_formats?: string[];
}

/** GET /api/requests */
export interface RequestListItem {
	id: string;
	book_id: string;
	book_title?: string | null;
	/** Some endpoints use `title` instead. */
	title?: string | null;
	author?: string | null;
	type: FormatType;
	status: string;
	narrator?: string | null;
	release_date?: string | null;
	/** True once Hardcover has been asked; with a null date it means "no date
	 *  exists", which is different from "not looked up yet". */
	release_date_fetched?: boolean;
	created_at?: string | null;
	requested_by_user_id?: string | null;
	requested_by_username?: string | null;
}

/** One book's worth of pending requests, from GET /api/requests/pending. */
export interface PendingGroup {
	book_id: string;
	book_title: string;
	author?: string | null;
	requests: {
		id: string;
		type: FormatType;
		created_at: string;
		requested_by?: string | null;
	}[];
}

export type HistoryEventType =
	| 'created'
	| 'state_change'
	| 'searched'
	| 'grabbed'
	| 'cancelled'
	| string;

/** GET /api/books/{id}/request-history */
export interface HistoryEvent {
	request_id: string;
	event_type: HistoryEventType;
	created_at?: string | null;
	/** Present when the join found the live request; otherwise inferred from the
	 *  `created` event's detail. */
	request_type?: FormatType | null;
	detail?: {
		type?: FormatType;
		status?: string;
		from?: string;
		to?: string;
		reason?: string;
		results?: number;
		title?: string;
		indexer?: string;
		size?: number;
		info_url?: string;
		/** auto_search_no_results: the closest thing found, and how close. */
		best_title?: string;
		best_score?: number;
		/** auto_search_unusable: how many were rejected, keyed by the reason. */
		rejected_by?: Record<string, number>;
		/** format_deleted: how many files went with the format. */
		files_removed?: number;
	} | null;
}
