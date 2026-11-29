# =====================================================================
# Noesis dashboard — multi-arch image (linux/amd64, linux/arm64 incl. Jetson)
# =====================================================================
#   docker build -t noesis-frontend ./frontend
#   docker run -p 3000:3000 -e BACKEND_BASE_URL=http://backend:8000 noesis-frontend
#
# BACKEND_BASE_URL is read at runtime by the /api/backend proxy route, so one
# image works against any backend.
# =====================================================================

# deps + builder run on the build machine's own architecture: their output
# (.next/standalone) is plain JavaScript with no native modules, so only the
# small runner stage is per-platform.  Cross-building for Jetson then needs no
# emulated `npm ci` / `next build`.
FROM --platform=$BUILDPLATFORM node:20-alpine AS deps
WORKDIR /app
RUN apk add --no-cache libc6-compat
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --include=dev

FROM --platform=$BUILDPLATFORM node:20-alpine AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 NODE_ENV=production
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN mkdir -p public && npm run build

FROM node:20-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000 \
    BACKEND_BASE_URL=http://backend:8000
RUN addgroup --system --gid 1001 nodejs && adduser --system --uid 1001 --ingroup nodejs nextjs
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
COPY --from=builder --chown=nextjs:nodejs /app/public ./public
USER nextjs
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:3000/login || exit 1
CMD ["node", "server.js"]
