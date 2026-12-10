# law-board: tldraw editor + @tldraw/sync rooms (ADR-0037). Built by `law install`; base image pinned by digest.
FROM node:24-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json tsconfig.server.json tsconfig.client.json vite.config.ts ./
COPY src ./src
RUN npm run build && npm prune --omit=dev

FROM node:24-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4
ENV NODE_ENV=production PORT=3020
WORKDIR /app
COPY --from=build /app/package.json ./
COPY --from=build /app/node_modules ./node_modules
COPY --from=build /app/dist ./dist
USER node
EXPOSE 3020
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:3020/healthz >/dev/null || exit 1
CMD ["node", "dist/server/server.js"]
