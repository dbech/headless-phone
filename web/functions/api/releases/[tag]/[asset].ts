import { handleReleaseAsset } from "../_handlers";
import type { PagesEnv } from "../_shared";

export const onRequest: PagesFunction<PagesEnv> = async (context) => {
  const tag = typeof context.params.tag === "string" ? context.params.tag : "";
  const asset = typeof context.params.asset === "string" ? context.params.asset : "";
  return handleReleaseAsset(context.request as unknown as Request, { tag, asset }) as unknown as ReturnType<
    PagesFunction<PagesEnv>
  >;
};
