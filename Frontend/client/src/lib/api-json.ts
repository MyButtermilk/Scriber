import { apiRequest } from "./queryClient";

/** For endpoints that always return JSON. Keep files, streams and empty responses on apiRequest. */
export async function apiJson<T = unknown>(...request: Parameters<typeof apiRequest>): Promise<T> {
  const response = await apiRequest(...request);
  return response.json();
}
