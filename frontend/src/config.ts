/**
 * Runtime configuration, read from `/config.js`, which the web container writes at start-up from its environment
 * (FP_AUTH_MODE, FP_ENTRA_*). One image therefore serves every environment, and nothing secret is involved: a SPA
 * client id and tenant id are public by design.
 */
export interface EntraConfig {
  tenantId: string;
  clientId: string;
  /** Delegated scope of the FactoryPulse API, e.g. `api://<api client id>/access_as_user`. */
  apiScope: string;
}

export interface RuntimeConfig {
  authMode: "dev" | "entra";
  entra: EntraConfig | null;
}

declare global {
  interface Window {
    __FP_CONFIG__?: { authMode?: string; entra?: Partial<EntraConfig> };
  }
}

export function parseConfig(raw: Window["__FP_CONFIG__"]): RuntimeConfig {
  if (raw?.authMode !== "entra") return { authMode: "dev", entra: null };
  const { tenantId, clientId, apiScope } = raw.entra ?? {};
  if (!tenantId || !clientId || !apiScope) {
    throw new Error("FP_AUTH_MODE=entra needs FP_ENTRA_TENANT_ID, FP_ENTRA_CLIENT_ID and FP_ENTRA_API_SCOPE");
  }
  return { authMode: "entra", entra: { tenantId, clientId, apiScope } };
}

export const config: RuntimeConfig = parseConfig(typeof window === "undefined" ? undefined : window.__FP_CONFIG__);
