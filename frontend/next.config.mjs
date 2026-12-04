/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  compress: true,
  // Self-contained server bundle for small Docker images (incl. Jetson/arm64).
  output: "standalone",
  experimental: {
    optimizePackageImports: ["lucide-react", "recharts"],
  },
  // Backend requests go through app/api/backend/[...path]/route.ts, which
  // reads BACKEND_BASE_URL at runtime (rewrites would bake it in at build).
};

export default nextConfig;
