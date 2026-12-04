FROM node:20-slim AS build
WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm install

# Vite inlines VITE_* env vars at build time, so the backend URL has to be
# supplied as a build arg (set per-environment in docker-compose*.yml) rather
# than read at container start like a typical server-side env var.
ARG VITE_BACKEND_URL=http://localhost:7860
ENV VITE_BACKEND_URL=${VITE_BACKEND_URL}

COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://localhost:80/ >/dev/null || exit 1
