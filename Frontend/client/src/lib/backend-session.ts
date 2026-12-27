// The session identity is opaque. Never put access tokens in query keys or events.
let session = { revision: 0, blocked: false };
const listeners = new Set<() => void>();

export function getBackendSession() {
  return session;
}

export function subscribeBackendSession(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function advanceBackendSession(blocked: boolean) {
  session = { revision: session.revision + 1, blocked };
  for (const listener of listeners) listener();
}
