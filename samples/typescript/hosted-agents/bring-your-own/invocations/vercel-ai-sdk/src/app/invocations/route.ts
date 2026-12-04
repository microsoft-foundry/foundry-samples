import { getFoundryModel } from "@/lib/foundry-model";
import { createInvocationsHandler } from "@/lib/invocations-handler";

export const runtime = "nodejs";

export const POST = createInvocationsHandler(getFoundryModel);
