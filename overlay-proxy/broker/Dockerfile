FROM node:22-alpine
WORKDIR /app
COPY overlay-proxy/broker/server.js overlay-proxy/broker/demo_states.json ./
COPY modules/flet_pages/overlays/pacing.html ./public/pacing.html
ENV BROKER_PORT=8080
EXPOSE 8080
USER node
CMD ["node", "server.js"]
