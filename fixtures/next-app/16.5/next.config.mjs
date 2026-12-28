const basePath = process.env.BASE_PATH ?? ''

/** @type {import('next').NextConfig} */
export default {
  basePath,
  assetPrefix: process.env.ASSET_PREFIX || undefined,
  // Next.js 16.5 would otherwise write an AGENTS.md into the checkout.
  agentRules: false,
  experimental: { agentUpgrade: false },
  turbopack: { root: import.meta.dirname },
  // With a basePath every route moves under it. These two stay reachable at the root as well, so a
  // supervisor can probe any fixture the same way. Next.js only allows that through a full URL.
  async rewrites() {
    if (!basePath) return []
    return ['/healthz', '/__bdev_marker'].map((source) => ({
      source,
      destination: `http://127.0.0.1:${process.env.PORT}${basePath}${source}`,
      basePath: false,
    }))
  },
}
