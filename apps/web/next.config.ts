import type { NextConfig } from "next";
import createBundleAnalyzer from "@next/bundle-analyzer";
import path from "node:path";

const withBundleAnalyzer = createBundleAnalyzer({
  enabled: process.env.ANALYZE === "true",
});

const nextConfig: NextConfig = {
  // Pin the monorepo root to avoid lockfile root inference issues.
  turbopack: {
    root: path.resolve(__dirname, "../.."),
  },

  // TypeScript errors fail the build (do not set ignoreBuildErrors: true)
  typescript: {
    ignoreBuildErrors: false,
  },

  // Enable standalone output only for production builds
  ...(process.env.NODE_ENV === "production" ? { output: "standalone" } : {}),

  // The service worker is a checked-in static file, not generated at build time.
  // Do not serve stale worker bytes when an existing registration checks for an update.
  async headers() {
    return [
      {
        source: "/sw.js",
        headers: [{ key: "Cache-Control", value: "no-store" }],
      },
    ];
  },
};

export default withBundleAnalyzer(nextConfig);