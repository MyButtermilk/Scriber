// Cache formatter instances, never formatted user data. Options in our UI are
// small plain records; unusual/prototype/getter-based options retain native
// Intl behavior by bypassing the cache.
const MAX_FORMATTERS = 32;
const numbers = new Map<string, Intl.NumberFormat>();
const dates = new Map<string, Intl.DateTimeFormat>();

function encodeOptionValue(value: unknown): string | null {
  if (value === undefined) return "";
  const kind = typeof value;
  if (kind === "string") return `s${(value as string).length}:${value as string}`;
  if (kind === "boolean") return value ? "b1" : "b0";
  if (kind === "number" && Number.isFinite(value as number)) return `n${String(value)}`;
  return null;
}

function optionsKey(locale: string, options?: object): string | null {
  if (options === undefined) return `${locale.length}:${locale}`;
  if (options === null) return null;
  const proto = Object.getPrototypeOf(options);
  if (proto !== Object.prototype && proto !== null) return null;

  const keys = Object.getOwnPropertyNames(options);
  const len = keys.length;
  if (len === 0) return `${locale.length}:${locale}`;

  if (len === 1) {
    const k0 = keys[0];
    const d0 = Object.getOwnPropertyDescriptor(options, k0);
    if (!d0 || !("value" in d0)) return null;
    const encoded = encodeOptionValue(d0.value);
    if (encoded === null) return null;
    return encoded === "" ? `${locale.length}:${locale}` : `${locale.length}:${locale}|${k0.length}:${k0}=${encoded}`;
  }

  if (len === 2) {
    if (keys[0] > keys[1]) {
      const tmp = keys[0];
      keys[0] = keys[1];
      keys[1] = tmp;
    }
  } else if (len === 3) {
    if (keys[0] > keys[1]) {
      const tmp = keys[0];
      keys[0] = keys[1];
      keys[1] = tmp;
    }
    if (keys[1] > keys[2]) {
      const tmp = keys[1];
      keys[1] = keys[2];
      keys[2] = tmp;
    }
    if (keys[0] > keys[1]) {
      const tmp = keys[0];
      keys[0] = keys[1];
      keys[1] = tmp;
    }
  } else {
    keys.sort();
  }

  let out = `${locale.length}:${locale}`;
  for (let i = 0; i < len; i += 1) {
    const k = keys[i];
    const descriptor = Object.getOwnPropertyDescriptor(options, k);
    if (!descriptor || !("value" in descriptor)) return null;
    const encoded = encodeOptionValue(descriptor.value);
    if (encoded === null) return null;
    if (encoded !== "") out += `|${k.length}:${k}=${encoded}`;
  }
  return out;
}

function cached<T>(cache: Map<string, T>, key: string | null, create: () => T): T {
  if (key === null) return create();
  const previous = cache.get(key);
  if (previous) return previous;
  const formatter = create();
  if (cache.size >= MAX_FORMATTERS) cache.delete(cache.keys().next().value!);
  cache.set(key, formatter);
  return formatter;
}

export function numberFormatter(locale: string, options?: Intl.NumberFormatOptions): Intl.NumberFormat {
  return cached(numbers, optionsKey(locale, options), () => new Intl.NumberFormat(locale, options));
}

export function dateFormatter(locale: string, options?: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  return cached(dates, optionsKey(locale, options), () => new Intl.DateTimeFormat(locale, options));
}

// Re-resolve the OS default time zone after the user returns to the app.
export function resetDateFormatters(): void {
  dates.clear();
}
