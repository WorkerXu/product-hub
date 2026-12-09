import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import fs from "node:fs";
import path from "node:path";

const prebootLogoPath = path.resolve(__dirname, "src/assets/preboot-logo.png");
const prebootLogoTag = 'src="./preboot-logo.png"';

export default defineConfig({
  base: "./",
  plugins: [
    {
      name: "web-inline-preboot-logo",
      transformIndexHtml: {
        order: "pre",
        handler(html) {
          if (!html.includes(prebootLogoTag)) {
            return html;
          }
          const encoded = fs.readFileSync(prebootLogoPath).toString("base64");
          return html.replace(prebootLogoTag, `src="data:image/png;base64,${encoded}"`);
        },
      },
    },
    react(),
    tailwindcss(),
  ],
  publicDir: path.resolve(__dirname, "./public"),
  resolve: {
    dedupe: [
      "react",
      "react-dom",
      "zustand",
      "@arco-design/web-react",
      "lucide-react",
      "@flowgram.ai/free-layout-editor",
      "@flowgram.ai/free-container-plugin",
      "@flowgram.ai/minimap-plugin",
    ],
    alias: {
      "@": path.resolve(__dirname, "./orchestrator/src"),
      "@protocol": path.resolve(__dirname, "../protocol"),
      "@desktop": path.resolve(__dirname, "./src"),
    },
  },
  build: {
    outDir: path.resolve(__dirname, "../dist-web"),
    emptyOutDir: true,
  },
  server: {
    port: 5174,
    fs: {
      allow: [".."],
    },
    proxy: {
      "/api/actuator": {
        target: `http://127.0.0.1:${process.env.PRODUCT_HUB_PORT || 8765}`,
        changeOrigin: true,
      },
      "/desktop": {
        target: `http://127.0.0.1:${process.env.PRODUCT_HUB_PORT || 8765}`,
        changeOrigin: true,
      },
      "/artifacts": {
        target: `http://127.0.0.1:${process.env.PRODUCT_HUB_PORT || 8765}`,
        changeOrigin: true,
      },
      "/ws/actuator": {
        target: `ws://127.0.0.1:${process.env.PRODUCT_HUB_PORT || 8765}`,
        ws: true,
      },
    },
  },
});
