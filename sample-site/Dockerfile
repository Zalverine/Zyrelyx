# syntax=docker/dockerfile:1
FROM node:22-alpine AS build
WORKDIR /site
COPY package.json package-lock.json ./
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -f /run/secrets/extra_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/extra_ca; fi; \
    npm ci
COPY . .
# Number of products (and product pages); raise it for the scaling benchmark.
ARG CATALOG_SIZE=6
RUN VITE_CATALOG_SIZE=$CATALOG_SIZE npm run build

FROM nginx:1.27-alpine
COPY --from=build /site/dist /usr/share/nginx/html
# Single-page app: unknown paths serve index.html so every route can be crawled.
RUN printf 'server {\n  listen 4173;\n  root /usr/share/nginx/html;\n  location / { try_files $uri /index.html; }\n}\n' > /etc/nginx/conf.d/default.conf
EXPOSE 4173
