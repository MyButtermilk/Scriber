import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";
import { readFileSync } from "node:fs";

const packageJson = JSON.parse(readFileSync(path.resolve(import.meta.dirname, "package.json"), "utf-8"));

function parseExplicitAllowedHosts(value: string | undefined): string[] {
  const hosts = (value ?? "")
    .split(",")
    .map((host) => host.trim())
    .filter(Boolean);

  for (const host of hosts) {
    if (
      host === "*" ||
      host === "true" ||
      host.startsWith(".") ||
      host.includes("://") ||
      host.includes("/") ||
      /\s/.test(host)
    ) {
      throw new Error(`Invalid SCRIBER_VITE_ALLOWED_HOSTS entry "${host}". Use exact hostnames separated by commas.`);
    }
  }

  return [...new Set(hosts)];
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  const allowLan = env.SCRIBER_VITE_ALLOW_LAN === "1";
  const explicitAllowedHosts = parseExplicitAllowedHosts(env.SCRIBER_VITE_ALLOWED_HOSTS);

  if (allowLan && explicitAllowedHosts.length === 0) {
    throw new Error("SCRIBER_VITE_ALLOW_LAN=1 requires explicit SCRIBER_VITE_ALLOWED_HOSTS.");
  }

  return {
    plugins: [react(), tailwindcss()],
    resolve: {
      alias: {
        "@": path.resolve(import.meta.dirname, "client", "src"),
        "@assets": path.resolve(import.meta.dirname, "attached_assets"),
      },
    },
    define: {
      __SCRIBER_APP_VERSION__: JSON.stringify(packageJson.version || ""),
    },
    css: {
      postcss: {
        plugins: [],
      },
    },
    root: path.resolve(import.meta.dirname, "client"),
    build: {
      outDir: path.resolve(import.meta.dirname, "dist/public"),
      emptyOutDir: true,
      rolldownOptions: {
        output: {
          codeSplitting: {
            includeDependenciesRecursively: false,
            groups: [
              {
                name: "vendor-react",
                priority: 50,
                test: /[\\/]node_modules[\\/](?:react|react-dom|scheduler)[\\/]/,
              },
              {
                name: "vendor-query",
                priority: 40,
                test: /[\\/]node_modules[\\/]@tanstack[\\/]/,
              },
              {
                name: "vendor-markdown",
                priority: 35,
                test: /[\\/]node_modules[\\/](?:react-markdown|remark-|mdast-|micromark|unist-|hast-|vfile|property-information|comma-separated-tokens|space-separated-tokens|decode-named-character-reference|trim-lines|trough|zwitch|unified|bail|is-plain-obj|devlop|ccount|character-entities|html-url-attributes|longest-streak|markdown-table|stringify-entities|escape-string-regexp)/,
              },
              {
                name: "vendor-icons",
                priority: 30,
                test: /[\\/]node_modules[\\/]lucide-react[\\/]/,
              },
              {
                name: "vendor-ui",
                priority: 25,
                test: /[\\/]node_modules[\\/](?:@radix-ui|@floating-ui|react-remove-scroll|react-style-singleton|use-callback-ref|use-sidecar|aria-hidden|cmdk)[\\/]/,
              },
              {
                name: "vendor-tauri",
                priority: 20,
                test: /[\\/]node_modules[\\/]@tauri-apps[\\/]/,
              },
              {
                name: "vendor-upload",
                priority: 15,
                test: /[\\/]node_modules[\\/](?:react-dropzone|file-selector|attr-accept)[\\/]/,
              },
            ],
          },
        },
      },
    },
    server: {
      // A file change must not hot-reload a measured interaction or invalidate its React providers.
      ...(env.SCRIBER_BROWSER_TEST === "1" ? { hmr: false as const, watch: null } : {}),
      host: allowLan ? "0.0.0.0" : "127.0.0.1",
      allowedHosts: ["localhost", ...(allowLan ? explicitAllowedHosts : [])],
      fs: {
        strict: true,
        deny: ["**/.*"],
      },
    },
  };
});
