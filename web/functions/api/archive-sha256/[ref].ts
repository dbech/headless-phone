import { handleArchiveSha256 } from "../releases/_handlers";
import type { PagesEnv } from "../releases/_shared";

export const onRequest: PagesFunction<PagesEnv> = async (context) => {
  const ref = typeof context.params.ref === "string" ? context.params.ref : "";
  return handleArchiveSha256(context.request, { ref }, { waitUntil: (p) => context.waitUntil(p) });
};
