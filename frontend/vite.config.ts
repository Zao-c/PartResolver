import { defineConfig } from "vite";

const apiPort = Number(process.env.PR_API_PORT || 8765);
if (!Number.isInteger(apiPort) || apiPort < 1 || apiPort > 65535) throw new Error("Invalid PR_API_PORT");
const target = "http://127.0.0.1:" + apiPort;
const proxy = {
  "/api": target,
  "^/legacy/?$": { target, rewrite: () => "/" },
  "^/(analytics\\.css|inventory-risk\\.html|work-order-impact\\.html)(\\?|$)": target,
};
export default defineConfig({
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", port: 4173, strictPort: true, proxy },
});
