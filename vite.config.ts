/// <reference types="vitest/config" />
import { defineConfig, loadEnv } from "vite";
import { resolve } from "path";
import react from "@vitejs/plugin-react-swc";
import tailwindcss from "@tailwindcss/vite";
import {
  writeFileSync,
  readdirSync,
  statSync,
  readFileSync,
  existsSync,
  mkdirSync,
} from "fs";
import { join } from "path";
import JSZip from "jszip";

import manifest from "./public/manifest.json";
const version = manifest.version;

// Custom plugin to zip dist contents
function zipDistContents() {
  return {
    name: "zip-dist-contents",
    writeBundle() {
      const distPath = resolve(__dirname, "dist");
      const zipPath = resolve(__dirname, "zip");
      const zipName = `pagepocket${version}.zip`;

      const zip = new JSZip();

      function addFilesToZip(dirPath: string, zipFolder: JSZip) {
        const items = readdirSync(dirPath);

        for (const item of items) {
          const itemPath = join(dirPath, item);
          const stat = statSync(itemPath);

          if (stat.isDirectory()) {
            const folder = zipFolder.folder(item);
            if (folder) {
              addFilesToZip(itemPath, folder);
            }
          } else {
            const content = readFileSync(itemPath);
            zipFolder.file(item, content);
          }
        }
      }

      addFilesToZip(distPath, zip);

      zip.generateAsync({ type: "nodebuffer" }).then((content) => {
        // Ensure zip directory exists
        if (!existsSync(zipPath)) {
          mkdirSync(zipPath, { recursive: true });
        }

        writeFileSync(join(zipPath, zipName), content);
      });
    },
  };
}

// Custom plugin to copy locale files to dist/locales
function copyLocaleFiles() {
  return {
    name: "copy-locale-files",
    writeBundle() {
      const localesSourcePath = resolve(__dirname, "src/i18n/locales");
      const localesDestPath = resolve(__dirname, "dist/locales");

      // Ensure locales directory exists in dist
      if (!existsSync(localesDestPath)) {
        mkdirSync(localesDestPath, { recursive: true });
      }

      // Copy all locale JSON files
      const localeFiles = readdirSync(localesSourcePath);
      for (const file of localeFiles) {
        if (file.endsWith(".json")) {
          const sourcePath = join(localesSourcePath, file);
          const destPath = join(localesDestPath, file);
          const content = readFileSync(sourcePath);
          writeFileSync(destPath, content);
        }
      }
    },
  };
}

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
  // (extension-upgrade-cloud-mode-ux D3 / task 3.1) A production build
  // without a server URL would ship an extension whose every download
  // fails — refuse to build. Dev/test builds are unaffected (the panel
  // renders the D3 not-configured state at runtime instead).
  const env = loadEnv(mode, __dirname, "");
  const serverUrl = env.VITE_SERVER_URL ?? process.env.VITE_SERVER_URL;
  if (mode === "production" && !serverUrl) {
    throw new Error(
      "[pagepocket] VITE_SERVER_URL is empty — a production build must " +
        "point at the PagePocket server (set it in .env or the environment).",
    );
  }
  // Since 5.1.0.3 sign-in is Google-only: without a client ID the
  // "Continue with Google" button is hidden and nobody can sign in.
  const googleClientId = (
    env.VITE_GOOGLE_CLIENT_ID ??
    process.env.VITE_GOOGLE_CLIENT_ID ??
    ""
  ).trim();
  if (
    mode === "production" &&
    !googleClientId.endsWith(".apps.googleusercontent.com")
  ) {
    throw new Error(
      "[pagepocket] VITE_GOOGLE_CLIENT_ID is " +
        (googleClientId ? "not a Google OAuth client ID" : "empty") +
        " — a production build needs the public OAuth client ID " +
        "(<id>.apps.googleusercontent.com) or Google sign-in, the only " +
        "sign-in method, is hidden (set it in .env or the environment; " +
        "see .env.example).",
    );
  }

  return {
    plugins: [react(), tailwindcss(), copyLocaleFiles(), zipDistContents()],
    test: {
      globals: true,
      setupFiles: ["./tests/setup.cjs"],
      exclude: ["tests/e2e/**", "node_modules/**"],
    },
    resolve: {
      alias: {
        // Redirect linkedom's canvas module to our custom shim
        // This prevents the "createCanvas is not a function" error in Service Worker
        // NOTE: Path is specific to linkedom@0.18.11 - verify on upgrades
        "linkedom/commonjs/canvas.cjs": resolve(
          __dirname,
          "src/utils/canvas-shim.cjs",
        ),
      },
    },
    // (D9 / task 10.4) Production backstop: mark console.log/console.debug as
    // pure so the minifier drops them from bundles when the result is unused.
    // Runtime silencing lives in src/common/logger.ts; this catches any
    // console.* call that still ships. No-op for the dev server (no minify).
    esbuild: {
      pure: ["console.log", "console.debug"],
    },
    build: {
      rollupOptions: {
        input: {
          sidePanel: resolve(__dirname, "sidePanel.html"),

          background: resolve(__dirname, "background.js"),

          // First-run welcome page (task 5.7) — opened by the install listener.
          welcome: resolve(__dirname, "welcome.html"),
        },
        output: {
          chunkFileNames: (chunkInfo) => {
            const name = chunkInfo.name || "chunk";
            // Ensure chunk names don't start with underscore
            const safeName = name.startsWith("_") ? name.substring(1) : name;
            return `${safeName}.[hash].js`;
          },
          assetFileNames: (assetInfo) => {
            const name = assetInfo.name || "asset";
            // Ensure asset names don't start with underscore
            const safeName = name.startsWith("_") ? name.substring(1) : name;
            return `${safeName}.[hash].[ext]`;
          },
          entryFileNames: "[name].js",
          dir: "dist",
          manualChunks: (id) => {
            // Split large dependencies into separate chunks for better caching
            if (id.includes("node_modules")) {
              // React core
              if (
                id.includes("react") ||
                id.includes("react-dom") ||
                id.includes("scheduler")
              ) {
                return "vendor-react";
              }
              // i18n libraries
              if (id.includes("i18next") || id.includes("react-i18next")) {
                return "vendor-i18n";
              }
              // JSZip for file compression
              if (id.includes("jszip")) {
                return "vendor-zip";
              }
              // HTML parsers
              if (id.includes("cheerio") || id.includes("linkedom")) {
                return "vendor-parser";
              }
              // Radix UI components
              if (id.includes("@radix-ui")) {
                return "vendor-ui";
              }
              // Lucide icons
              if (id.includes("lucide-react")) {
                return "vendor-icons";
              }
              // All other node_modules
              return "vendor";
            }
            // Locale files - each language gets its own chunk
            if (id.includes("/i18n/locales/")) {
              const match = id.match(/locales\/([^.]+)\.json/);
              if (match) {
                return `locale-${match[1]}`;
              }
            }
          },
        },
      },
    },
  };
});
