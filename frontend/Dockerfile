# Web app: static build served by nginx, which also proxies /api to the API (one origin, as in Azure).
# Runtime settings come from the environment: FP_API_UPSTREAM (nginx template) and FP_AUTH_MODE / FP_ENTRA_* (config.js).
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginx:1.30-alpine
# Base images lag security fixes by days; take the fixed packages now (Trivy gates the build, see build.yml).
# PATCH_DAY (the build date, from build.yml) re-runs this layer daily instead of reusing a stale cached one.
ARG PATCH_DAY=unset
RUN echo "OS packages as of $PATCH_DAY" && apk upgrade --no-cache
ENV FP_API_UPSTREAM=http://api:8000 \
    FP_AUTH_MODE=dev \
    NGINX_ENVSUBST_FILTER=^FP_
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY nginx-security-headers.conf /etc/nginx/fp-security-headers.conf
COPY docker/15-fp-resolver.sh /docker-entrypoint.d/15-fp-resolver.sh
COPY docker/40-fp-config.sh /docker-entrypoint.d/40-fp-config.sh
COPY --from=build /app/dist /usr/share/nginx/html
# Run unprivileged (port 8080 needs no root): nginx and the entrypoint scripts write only the rendered config, the
# resolver include, config.js, the cache and the pid file, so those alone belong to the nginx user.
RUN sed -i -e '/^user /d' -e 's#^pid .*#pid /tmp/nginx.pid;#' /etc/nginx/nginx.conf \
 && touch /etc/nginx/fp-resolver.conf /usr/share/nginx/html/config.js \
 && chown -R nginx:nginx /var/cache/nginx /etc/nginx/conf.d /etc/nginx/fp-resolver.conf /usr/share/nginx/html/config.js
USER nginx
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
