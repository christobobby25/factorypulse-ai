/**
 * Entra ID sign-in (FP_AUTH_MODE=entra): MSAL redirect flow with PKCE against the `factorypulse-web` SPA
 * registration, requesting the API's delegated `access_as_user` scope. Loaded on demand, so the local
 * development build never downloads MSAL.
 */
import type { AccountInfo, IPublicClientApplication } from "@azure/msal-browser";
import type { EntraConfig } from "./config";

export interface EntraSession {
  account: AccountInfo | null;
  /** A current access token for the API, renewed silently by MSAL; falls back to a redirect when consent or MFA is needed. */
  accessToken: () => Promise<string | null>;
  login: () => Promise<void>;
  logout: () => Promise<void>;
}

export async function startEntra(cfg: EntraConfig): Promise<EntraSession> {
  const msal = await import("@azure/msal-browser");
  const pca: IPublicClientApplication = await msal.createStandardPublicClientApplication({
    auth: {
      clientId: cfg.clientId,
      authority: `https://login.microsoftonline.com/${cfg.tenantId}`,
      redirectUri: `${window.location.origin}/`,
      postLogoutRedirectUri: `${window.location.origin}/login`,
    },
    cache: { cacheLocation: "sessionStorage" },
  });
  const result = await pca.handleRedirectPromise();
  const account = result?.account ?? pca.getActiveAccount() ?? pca.getAllAccounts()[0] ?? null;
  if (account) pca.setActiveAccount(account);
  const scopes = [cfg.apiScope];

  return {
    account,
    async accessToken() {
      const active = pca.getActiveAccount();
      if (!active) return null;
      try {
        return (await pca.acquireTokenSilent({ scopes, account: active })).accessToken;
      } catch (e) {
        if (e instanceof msal.InteractionRequiredAuthError) {
          await pca.acquireTokenRedirect({ scopes, account: active });
          return null;
        }
        throw e;
      }
    },
    login: () => pca.loginRedirect({ scopes }),
    logout: () => pca.logoutRedirect({ account: pca.getActiveAccount() ?? undefined }),
  };
}
