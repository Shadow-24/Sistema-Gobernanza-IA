import fs from "fs";
import path from "path";
import { defineConfig, type Connect, type Plugin } from "vite";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";

const apiPort = Number(process.env.API_PORT || "8000");
const apiProxy = {
  "/api": {
    target: `http://127.0.0.1:${apiPort}`,
    changeOrigin: true,
  },
};

// publicDir está desactivado para no copiar public/imports (≈77 MB de fuentes) a dist. Esas fuentes
// solo se sirven autenticadas por /api/source-files. Lo único público son las fuentes de PDF.js:
// en desarrollo se sirven desde public/pdfjs y en el build se copian a dist/pdfjs.
const PUBLIC_ASSET_DIR = "pdfjs";

const listFiles = (dir: string): string[] =>
  fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    return entry.isDirectory() ? listFiles(full) : entry.isFile() ? [full] : [];
  });

const servePublicAssets = (): Plugin => {
  const publicRoot = path.join(__dirname, "public");
  const middleware: Connect.NextHandleFunction = (req, res, next) => {
    const url = decodeURIComponent((req.url ?? "").split("?")[0]);
    if (!url.startsWith(`/${PUBLIC_ASSET_DIR}/`) || url.includes("..")) return next();
    const file = path.join(publicRoot, url);
    if (!fs.existsSync(file) || !fs.statSync(file).isFile()) return next();
    res.setHeader("Content-Type", "application/octet-stream");
    fs.createReadStream(file).pipe(res);
  };
  return {
    name: "serve-public-assets",
    configureServer: (server) => { server.middlewares.use(middleware); },
    configurePreviewServer: (server) => { server.middlewares.use(middleware); },
    generateBundle() {
      for (const file of listFiles(path.join(publicRoot, PUBLIC_ASSET_DIR))) {
        this.emitFile({
          type: "asset",
          fileName: path.relative(publicRoot, file).split(path.sep).join("/"),
          source: fs.readFileSync(file),
        });
      }
    },
  };
};

export default defineConfig({
  publicDir: false,
  server: {
    host: "127.0.0.1",
    proxy: apiProxy,
  },
  preview: {
    host: "127.0.0.1",
    proxy: apiProxy,
  },
  plugins: [react(), tailwindcss(), servePublicAssets()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  assetsInclude: ["**/*.svg", "**/*.csv"],
});
