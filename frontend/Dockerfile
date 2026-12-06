# Frontend: the static web pages, plus a reverse proxy to the backend for /api and /ws.
# Build context is the repository root:  docker build -f frontend/Dockerfile .
FROM nginx:1.27-alpine
COPY frontend/nginx.conf /etc/nginx/templates/default.conf.template
COPY web/index.html /usr/share/nginx/html/index.html
COPY web/ /usr/share/nginx/html/static/
ENV BACKEND_URL=http://backend:8080
EXPOSE 80
