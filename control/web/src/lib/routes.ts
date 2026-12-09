import { canonicalRecipeSelector, type LibraryViewRecipe } from "../api/types";
import type { MouseEvent } from "react";

/** The library pages a path can name. */
export const LibraryPath = { ROOT: "root", MODELS: "models", RECIPES: "recipes" } as const;

export type LibraryRoute =
  | { kind: typeof LibraryPath.ROOT }
  | { kind: typeof LibraryPath.MODELS; modelKey: string }
  | { kind: typeof LibraryPath.RECIPES; selector: string };

function decode(value: string): string | undefined {
  try {
    return decodeURIComponent(value);
  } catch {
    return undefined;
  }
}

export function libraryRoute(path: string): LibraryRoute {
  if (path === "/library" || path === "/library/") return { kind: LibraryPath.ROOT };
  const model = /^\/library\/models\/([^/]+)$/.exec(path);
  if (model) {
    const modelKey = decode(model[1] ?? "");
    if (modelKey !== undefined && modelKey !== "~unlinked")
      return { kind: LibraryPath.MODELS, modelKey };
  }
  const recipe = /^\/library\/recipes\/([^/]+)$/.exec(path);
  if (recipe) {
    const selector = decode(recipe[1] ?? "");
    if (selector !== undefined) return { kind: LibraryPath.RECIPES, selector };
  }
  return { kind: LibraryPath.ROOT };
}

export function modelKey(model: {
  publisher: string;
  slug: string;
  content_sha256: string;
}): string {
  return `${model.publisher}/${model.slug}@${model.content_sha256}`;
}

export function modelLibraryPath(modelKey: string): string {
  return `/library/models/${encodeURIComponent(modelKey)}`;
}

/**
 * A recipe page: by selector for browsing (the newest revision), or by revision for a running workload,
 * so the page opens the exact revision that runs. Never a recipe id.
 */
export function recipeLibraryPath(
  recipe:
    | Pick<LibraryViewRecipe, "publisher" | "slug">
    | { selector: string }
    | { revision: string },
): string {
  const target =
    "revision" in recipe
      ? recipe.revision
      : "selector" in recipe
        ? recipe.selector
        : canonicalRecipeSelector(recipe);
  return `/library/recipes/${encodeURIComponent(target)}`;
}

const SPARK_PATH = /^\/sparks\/([^/]+)$/;

/** The Spark's own page. The id, not the name: it survives a rename and is what the API addresses. */
export function sparkPath(id: string): string {
  return `/sparks/${encodeURIComponent(id)}`;
}

/** The Spark id a path names, or null when the path is not a Spark page. */
export function sparkRouteId(pathname: string): string | null {
  const match = SPARK_PATH.exec(pathname);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1] as string);
  } catch {
    return null;
  }
}

/**
 * True, after preventing the browser's default, only for a plain primary click
 * that nothing else handled. A modified click (new tab, new window, download)
 * and a middle click keep the browser's own link behaviour.
 */
export function interceptPlainClick(event: MouseEvent<HTMLAnchorElement>): boolean {
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  )
    return false;
  event.preventDefault();
  return true;
}
