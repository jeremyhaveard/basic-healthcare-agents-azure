# UI: build the React app, serve it with unprivileged nginx which also proxies /api to the runtime.
FROM node:22-alpine AS build
WORKDIR /src
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM nginxinc/nginx-unprivileged:1.27-alpine
# The nginx image runs envsubst on /etc/nginx/templates/*.template at startup.
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /src/dist /usr/share/nginx/html
ENV RUNTIME_URL=http://runtime:8000
EXPOSE 8080
