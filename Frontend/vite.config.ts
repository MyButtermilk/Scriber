import { defineConfig, loadEnv, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "path";
import { readFileSync } from "node:fs";
import { staticChunkGraph } from "./scripts/startup-chunks.ts";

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

const SOURCE = path.resolve(import.meta.dirname, "client", "src").replaceAll("\\", "/");

/**
 * Which modules each window needs before its first frame. The main window's own
 * part becomes one chunk instead of dozens of small ones, without the tray and
 * the overlay loading it. The build fails if a page slips back into that part
 * or if it outgrows its budget.
 */
function startupChunks() {
  const windows = {
    entry: "main.tsx",
    main: "App.tsx",
    tray: "components/TrayPanel.tsx",
    overlay: "components/NativeRecordingOverlay.tsx",
  };
  type Window = keyof typeof windows;
  const needs = {} as Record<Window, Set<string>>;
  const liveMic = "pages/LiveMic.tsx";
  let liveMicModules = new Set<string>();
  const isMain = (id: string) => needs.main.has(id);
  const plugin: Plugin = {
    name: "scriber-startup-chunks",
    apply: "build",
    buildEnd(error) {
      if (error) return;
      const staticModules = (file: string) => {
        const reached = new Set<string>();
        const queue = [`${SOURCE}/${file}`];
        for (let id = queue.pop(); id !== undefined; id = queue.pop()) {
          if (reached.has(id)) continue;
          const module = this.getModuleInfo(id);
          if (!module) this.error(`Startup module ${id} is not part of the build.`);
          reached.add(id);
          queue.push(...module.importedIds);
        }
        return reached;
      };
      for (const [name, file] of Object.entries(windows) as [Window, string][]) {
        const reached = staticModules(file);
        needs[name] = reached;
        const page = [...reached].find((id) => id.startsWith(`${SOURCE}/pages/`));
        if (page) this.error(`${file} imports ${page} statically. Load pages through lib/route-preload.ts.`);
      }
      liveMicModules = staticModules(liveMic);
    },
    generateBundle(_options, bundle) {
      const chunks = Object.values(bundle).filter((file) => file.type === "chunk");
      const reachable = staticChunkGraph(chunks);
      const loadedWith = (...sources: string[]) => {
        const files = new Set(chunks.filter((chunk) => chunk.isEntry));
        for (const source of sources) {
          const owner = chunks.find((chunk) => chunk.moduleIds.includes(`${SOURCE}/${source}`));
          if (!owner) this.error(`${source} has no code of its own. Update the startup budget check.`);
          files.add(owner);
        }
        return reachable(files);
      };
      const check = (subject: string, size: number, budget: number) => {
        if (size > budget * 1000) {
          this.error(`${subject} loads ${Math.ceil(size / 1000)} kB. Its budget is ${budget} kB.`);
        }
      };
      const codeSize = (files: typeof chunks) => files.reduce((sum, file) => sum + Buffer.byteLength(file.code), 0);

      for (const name of ["main", "tray", "overlay"] as const) {
        check(`The code of the ${name} window`, codeSize(loadedWith(windows[name])), STARTUP_BUDGET_KB[name]);
      }

      const page = loadedWith(windows.main, liveMic, "i18n/translations/de/de-startup.ts");
      const styles = new Set(page.flatMap((chunk) => [...(chunk.viteMetadata?.importedCss ?? [])]));
      const styleSize = [...styles].reduce((sum, name) => {
        const file = bundle[name];
        return sum + (file?.type === "asset" ? Buffer.byteLength(file.source) : 0);
      }, 0);
      check("The German Live Mic page", codeSize(page) + styleSize, STARTUP_BUDGET_KB.germanLiveMic);
    },
    writeBundle(_options, bundle) {
      // The code lists the files to request with each window. A minifier that
      // merges the window imports drops the stylesheets of all but one of them.
      const chunks = Object.values(bundle).filter((file) => file.type === "chunk");
      for (const name of ["main", "tray", "overlay"] as const) {
        const chunk = chunks.find((file) => file.moduleIds.includes(`${SOURCE}/${windows[name]}`));
        const styles = [...(chunk?.viteMetadata?.importedCss ?? [])];
        if (!styles.length || !styles.every((file) => chunks.some((other) => other.code.includes(file)))) {
          this.error(`The ${name} window does not request its stylesheet.`);
        }
      }
    },
  };
  return {
    plugin,
    groups: [
      { name: "base", priority: 15, test: (id: string) => needs.entry.has(id) },
      {
        name: "windows",
        priority: 10,
        test: (id: string) => isMain(id) && (needs.tray.has(id) || needs.overlay.has(id)),
      },
      { name: "workspace", priority: 5, test: isMain },
      {
        // Group small components shared by several lazy pages. Using the
        // microphone graph keeps settings and editor code off the first page.
        name: "page-ui",
        priority: 1,
        minShareCount: 4,
        test: (id: string) =>
          id.startsWith(SOURCE + "/components/") &&
          liveMicModules.has(id) &&
          !Object.values(needs).some((modules) => modules.has(id)),
      },
    ],
  };
}

// main, tray and overlay: minified code of the window without its page and
// translations. germanLiveMic: all code and styles until the German Live Mic
// page is visible. Lower a budget when the code shrinks. Raise it only for code
// that the first frame needs.
const STARTUP_BUDGET_KB = { main: 625, tray: 410, overlay: 415, germanLiveMic: 1110 };

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, import.meta.dirname, "");
  const allowLan = env.SCRIBER_VITE_ALLOW_LAN === "1";
  const explicitAllowedHosts = parseExplicitAllowedHosts(env.SCRIBER_VITE_ALLOWED_HOSTS);

  if (allowLan && explicitAllowedHosts.length === 0) {
    throw new Error("SCRIBER_VITE_ALLOW_LAN=1 requires explicit SCRIBER_VITE_ALLOWED_HOSTS.");
  }

  const startup = startupChunks();

  return {
    plugins: [react(), tailwindcss(), startup.plugin],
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
                name: "vendor-tauri",
                priority: 20,
                test: /[\\/]node_modules[\\/]@tauri-apps[\\/]/,
              },
              ...startup.groups,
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
