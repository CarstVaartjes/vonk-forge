import { createContext, useContext, useMemo } from "react";
import type { ReactNode } from "react";
import type { LibraryVocabulary } from "../../api/types";

const VocabularyContext = createContext<LibraryVocabulary | null>(null);

/** The words of the synced release: the Controller serves them, nothing here spells one. */
export function LibraryVocabularyProvider({
  children,
  vocabulary,
}: {
  children: ReactNode;
  vocabulary: LibraryVocabulary | null;
}) {
  return <VocabularyContext.Provider value={vocabulary}>{children}</VocabularyContext.Provider>;
}

/** A capability the release does not publish (a newer one) is shown by its name. */
export function useCapabilityWords() {
  const vocabulary = useContext(VocabularyContext);
  return useMemo(() => {
    const categories = new Map(vocabulary?.categories.map((item) => [item.id, item.label]));
    const capabilities = new Map(vocabulary?.capabilities.map((item) => [item.name, item]));
    return {
      label: (name: string) => capabilities.get(name)?.label ?? name,
      /** "Category: what it does", or undefined for a name the release does not publish. */
      title: (name: string) => {
        const item = capabilities.get(name);
        return item && `${categories.get(item.category) ?? item.category}: ${item.description}`;
      },
    };
  }, [vocabulary]);
}

/** What the release says a qualification status means. */
export function useStatusMeaning(): (status: string) => string | undefined {
  const vocabulary = useContext(VocabularyContext);
  return useMemo(() => {
    const meanings = new Map(vocabulary?.statuses.map((item) => [item.status, item.meaning]));
    return (status: string) => meanings.get(status);
  }, [vocabulary]);
}

/** Whether the release counts a qualification status as verified (worked on hardware). */
export function useStatusVerified(): (status: string) => boolean {
  const vocabulary = useContext(VocabularyContext);
  return useMemo(() => {
    const verified = new Set(
      vocabulary?.statuses.filter((item) => item.verified).map((item) => item.status),
    );
    return (status: string) => verified.has(status);
  }, [vocabulary]);
}

/** What the release says a quick-probe suite measures. */
export function useProbeSuiteMeaning(): (suite: string) => string | undefined {
  const vocabulary = useContext(VocabularyContext);
  return useMemo(() => {
    const meanings = new Map(
      (vocabulary?.quick_probe_suites ?? []).map((item) => [item.suite, item.meaning]),
    );
    return (suite: string) => meanings.get(suite);
  }, [vocabulary]);
}

/** The published label for a quick-probe lane; an unlisted lane shows its name. */
export function useProbeLaneLabel(): (lane: string) => string {
  const vocabulary = useContext(VocabularyContext);
  return useMemo(() => {
    const labels = new Map(
      (vocabulary?.quick_probe_lanes ?? []).map((item) => [item.lane, item.label]),
    );
    return (lane: string) => labels.get(lane) ?? lane;
  }, [vocabulary]);
}
