// Microsoft Entra ID sign-in with MSAL (OAuth 2.0 auth code + PKCE; no secrets in the browser).
// The access token (audience: this app's API, scope agents.access) is sent as a bearer token to
// /api; the runtime validates it and forwards it to the A2A agents, which validate it again.
import {
  InteractionRequiredAuthError,
  PublicClientApplication,
  type AccountInfo,
} from '@azure/msal-browser'

interface AuthConfig {
  enabled: boolean
  tenant_id: string
  client_id: string
  scopes: string[]
}

let pca: PublicClientApplication | null = null
let scopes: string[] = []

/** Loads the public auth config and completes a sign-in redirect if one is in progress. */
export async function initAuth(): Promise<{ enabled: boolean; account: AccountInfo | null }> {
  const cfg: AuthConfig = await fetch('/api/auth-config').then((r) => r.json())
  if (!cfg.enabled) return { enabled: false, account: null } // local dev without Entra
  scopes = cfg.scopes
  pca = new PublicClientApplication({
    auth: {
      clientId: cfg.client_id,
      authority: `https://login.microsoftonline.com/${cfg.tenant_id}`,
      redirectUri: `${window.location.origin}/`,
      postLogoutRedirectUri: `${window.location.origin}/`,
    },
    cache: { cacheLocation: 'sessionStorage' }, // tokens don't outlive the browser tab
  })
  await pca.initialize()
  const result = await pca.handleRedirectPromise()
  const account = result?.account ?? pca.getAllAccounts()[0] ?? null
  if (account) pca.setActiveAccount(account)
  return { enabled: true, account }
}

export function login(): Promise<void> {
  if (!pca) return Promise.resolve()
  return pca.loginRedirect({ scopes, prompt: 'select_account' })
}

export function logout(): Promise<void> {
  if (!pca) return Promise.resolve()
  return pca.logoutRedirect({ account: pca.getActiveAccount() ?? undefined })
}

/** A fresh access token for the agents API (silently refreshed), or null when auth is off. */
export async function getAccessToken(): Promise<string | null> {
  if (!pca) return null
  const account = pca.getActiveAccount()
  if (!account) return null
  try {
    return (await pca.acquireTokenSilent({ scopes, account })).accessToken
  } catch (err) {
    if (err instanceof InteractionRequiredAuthError) await pca.acquireTokenRedirect({ scopes, account })
    throw err
  }
}

export async function authHeaders(): Promise<Record<string, string>> {
  const token = await getAccessToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
}
