import { handleReleasesIndex } from "./_handlers";
import type { PagesEnv } from "./_shared";

export const onRequest: PagesFunction<PagesEnv> = async (context) => {
  return handleReleasesIndex(context.request as unknown as Request, context.env, {
    waitUntil: (p) => context.waitUntil(p),
  }) as unknown as ReturnType<PagesFunction<PagesEnv>>;
};
