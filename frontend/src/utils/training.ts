import type { IndexingStatus, TrainingContent } from "../api/types";
import type { BadgeTone } from "../components/ui/Badge";

/** Polling interval while at least one document is being indexed. */
export const INDEXING_POLL_INTERVAL_MS = 2000;

/** `pending` (queued or waiting for a retry) and `processing` are both "in progress". */
export function isIndexing(status: IndexingStatus): boolean {
  return status === "pending" || status === "processing";
}

/** True while the background worker still has work to do on these documents. */
export function isIndexingInProgress(docs: TrainingContent[] | undefined): boolean {
  return (docs ?? []).some((doc) => isIndexing(doc.indexing_status));
}

/** Polling decision for TanStack Query: poll only while something is in progress. */
export function trainingRefetchInterval(docs: TrainingContent[] | undefined): number | false {
  return isIndexingInProgress(docs) ? INDEXING_POLL_INTERVAL_MS : false;
}

export const INDEXING_STATUS_DISPLAY: Record<IndexingStatus, { label: string; tone: BadgeTone }> = {
  pending: { label: "en cours", tone: "blue" },
  processing: { label: "en cours", tone: "blue" },
  indexed: { label: "prêt", tone: "emerald" },
  failed: { label: "échec", tone: "red" },
};
