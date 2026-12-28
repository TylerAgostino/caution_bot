FROM node:22-alpine
WORKDIR /app
COPY overlay-proxy/broker/server.js ./
COPY modules/flet_pages/overlays/pacing.html ./public/pacing.html
COPY modules/flet_pages/overlays/overlay.html ./public/overlay.html
ENV BROKER_PORT=8080
EXPOSE 8080
USER node
CMD ["node", "server.js"]
