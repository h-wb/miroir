// The viewer verifies the short-lived cookie; only serve can renew it.
let refreshing;

async function refresh() {
  const response = await fetch("/auth/refresh", {
    method: "POST",
    credentials: "same-origin",
    redirect: "error",
  }).catch(() => null);
  if (response?.status === 204) return true;
  location.assign("/login");
  return false;
}

export async function timelineFetch(url, options = {}) {
  const init = { ...options, credentials: "same-origin" };
  const response = await fetch(url, init);
  if (response.status !== 401) return response;
  const body = await response.clone().json().catch(() => null);
  if (body?.error !== "expired" || options.signal?.aborted) return response;
  refreshing ??= refresh().finally(() => { refreshing = undefined; });
  return await refreshing && !options.signal?.aborted ? fetch(url, init) : response;
}
