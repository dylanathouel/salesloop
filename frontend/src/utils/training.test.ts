import { describe, expect, it } from "vitest";

import type { IndexingStatus, TrainingContent } from "../api/types";
import {
  INDEXING_POLL_INTERVAL_MS,
  INDEXING_STATUS_DISPLAY,
  isIndexingInProgress,
  trainingRefetchInterval,
} from "./training";

function doc(indexing_status: IndexingStatus): TrainingContent {
  return {
    id: crypto.randomUUID(),
    title: "Doc",
    raw_content: "",
    content_type: "text",
    is_embedded: indexing_status === "indexed",
    indexing_status,
    indexing_error: null,
    chunk_metadata: {},
    created_at: "2026-12-02T10:00:00Z",
  };
}

describe("isIndexingInProgress", () => {
  it("est faux sans documents", () => {
    expect(isIndexingInProgress(undefined)).toBe(false);
    expect(isIndexingInProgress([])).toBe(false);
  });

  it("est vrai si un document est en attente ou en traitement", () => {
    expect(isIndexingInProgress([doc("indexed"), doc("pending")])).toBe(true);
    expect(isIndexingInProgress([doc("processing")])).toBe(true);
  });

  it("est faux quand tout est terminé (prêt ou échec)", () => {
    expect(isIndexingInProgress([doc("indexed"), doc("failed")])).toBe(false);
  });
});

describe("trainingRefetchInterval", () => {
  it("rafraîchit tant qu'une indexation est en cours, puis s'arrête", () => {
    expect(trainingRefetchInterval([doc("pending")])).toBe(INDEXING_POLL_INTERVAL_MS);
    expect(trainingRefetchInterval([doc("indexed")])).toBe(false);
  });
});

describe("INDEXING_STATUS_DISPLAY", () => {
  it("affiche en cours / prêt / échec", () => {
    expect(INDEXING_STATUS_DISPLAY.pending.label).toBe("en cours");
    expect(INDEXING_STATUS_DISPLAY.processing.label).toBe("en cours");
    expect(INDEXING_STATUS_DISPLAY.indexed.label).toBe("prêt");
    expect(INDEXING_STATUS_DISPLAY.failed.label).toBe("échec");
  });
});
