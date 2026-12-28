#!/usr/bin/env node
/**
 * Always-on overlay broker.
 *
 * Serves the broadcast/consolidated overlay, the F1-only route, and the
 * driver Code 69 pacing page. The local bot is behind race control's NAT, so
 * it dials out to /ingest/*; the broker replays current state to every viewer
 * and keeps each SSE socket open indefinitely.
 *
 *  - page loads before the bot runs   -> blank until the first ingest
 *  - bot starts / restarts            -> first ingest replays current state
 *  - bot dies mid-stream              -> inactive after BROKER_STALE_MS
 *
 * Env:
 *   BROKER_PORT          HTTP port (default 8080)
 *   BROKER_TOKEN         shared secret required on x-broker-token (required
 *                        unless BROKER_ALLOW_NO_AUTH=1 for local development)
 *   BROKER_ALLOW_NO_AUTH set to 1 to run with an unauthenticated ingest (dev)
 *   BROKER_STALE_MS      no ingest for this long -> inactive (default 5000)
 */
'use strict';

const http = require('http');
const fs = require('fs');
const path = require('path');

const PORT = parseInt(process.env.BROKER_PORT || '8080', 10);
const TOKEN = process.env.BROKER_TOKEN || '';
const STALE_MS = parseInt(process.env.BROKER_STALE_MS || '5000', 10);
const MAX_BODY = 256 * 1024;

if (!TOKEN && process.env.BROKER_ALLOW_NO_AUTH !== '1') {
    console.error(
        'BROKER_TOKEN is not set; the ingest endpoint would be writable by ' +
            'anyone. Set BROKER_TOKEN, or BROKER_ALLOW_NO_AUTH=1 for local dev.'
    );
    process.exit(1);
}

const PUBLIC_DIR = path.join(__dirname, 'public');
const REPO_OVERLAY_DIR = path.join(__dirname, '..', '..', 'modules', 'flet_pages', 'overlays');

const HTML_FILES = {
    overlay: [
        path.join(PUBLIC_DIR, 'overlay.html'),
        path.join(REPO_OVERLAY_DIR, 'overlay.html'),
    ],
    pacing: [
        path.join(PUBLIC_DIR, 'pacing.html'),
        path.join(REPO_OVERLAY_DIR, 'pacing.html'),
    ],
};

const FONTS_DIR_CANDIDATES = [
    path.join(PUBLIC_DIR, 'fonts'),
    path.join(__dirname, '..', '..', 'modules', 'flet_pages', 'fonts'),
];

// ---- state ---------------------------------------------------------------- //

const streamState = {
    pacing: { latest: {}, lastIngest: 0, viewers: new Set(), live: false },
    f1: { latest: null, lastIngest: 0, viewers: new Set(), live: false },
    rc: { latest: null, lastIngest: 0, viewers: new Set(), live: false },
};

function isLive(name) {
    const last = streamState[name].lastIngest;
    return last > 0 && Date.now() - last <= STALE_MS;
}

function currentPayload(name, key) {
    if (!isLive(name)) {
        if (name === 'pacing') return { active: false };
        return name === 'f1' ? {} : null;
    }
    const latest = streamState[name].latest;
    if (name === 'pacing') return (key && latest[key]) || { active: false };
    return latest || (name === 'f1' ? {} : null);
}

function broadcastStream(name, keyForViewer = () => undefined) {
    const state = streamState[name];
    for (const viewer of state.viewers) {
        const payload = currentPayload(name, keyForViewer(viewer));
        if (payload === null) continue;
        try {
            viewer.res.write(`data: ${JSON.stringify(payload)}\n\n`);
        } catch (_) {
            // dead socket; the close handler removes it
        }
    }
}

// Transitions are explicit so a connection opened while live also goes blank
// when the bot stops feeding the broker.
setInterval(() => {
    for (const kind of Object.keys(streamState)) {
        const state = streamState[kind];
        const live = isLive(kind);
        if (state.live === live) continue;
        state.live = live;
        if (!live) broadcastStream(kind, (viewer) => viewer.key);
    }
}, 1000);

// Keepalive comments so proxies never idle out a viewer connection.
setInterval(() => {
    for (const stream of Object.values(streamState)) {
        for (const viewer of stream.viewers) {
            try {
                viewer.res.write(': ping\n\n');
            } catch (_) {
                // dead socket; the close handler removes it
            }
        }
    }
}, 15000);

// ---- server helpers ------------------------------------------------------- //

function send(res, code, type, body) {
    res.writeHead(code, { 'Content-Type': type, 'Access-Control-Allow-Origin': '*' });
    res.end(body);
}

function serveHtml(res, kind) {
    const file = HTML_FILES[kind].find((candidate) => fs.existsSync(candidate));
    if (!file) return send(res, 500, 'text/plain', `${kind}.html missing`);
    fs.readFile(file, (err, data) => {
        if (err) return send(res, 500, 'text/plain', `${kind}.html missing`);
        res.writeHead(200, {
            'Content-Type': 'text/html; charset=utf-8',
            'Cache-Control': 'no-cache',
        });
        res.end(data);
    });
}

function serveFont(res, name) {
    if (!/^[A-Za-z0-9._-]+\.(ttf|otf|woff2?)$/.test(name)) {
        return send(res, 400, 'text/plain', 'invalid font name');
    }
    const file = FONTS_DIR_CANDIDATES
        .map((directory) => path.join(directory, name))
        .find((candidate) => fs.existsSync(candidate));
    if (!file) return send(res, 404, 'text/plain', 'font not found');
    fs.readFile(file, (err, data) => {
        if (err) return send(res, 500, 'text/plain', 'font read failed');
        res.writeHead(200, {
            'Content-Type': 'font/ttf',
            'Cache-Control': 'public, max-age=86400',
        });
        res.end(data);
    });
}

function openSse(res, kind, key) {
    res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
        'Access-Control-Allow-Origin': '*',
    });
    const viewer = { res, key };
    streamState[kind].viewers.add(viewer);
    const initial = currentPayload(kind, key);
    if (initial !== null) {
        res.write(`data: ${JSON.stringify(initial)}\n\n`);
    }
    res.on('close', () => streamState[kind].viewers.delete(viewer));
}

function ingest(req, res, kind) {
    if (TOKEN && req.headers['x-broker-token'] !== TOKEN) {
        return send(res, 401, 'application/json', '{"error":"bad token"}');
    }
    let size = 0;
    let aborted = false;
    const chunks = [];
    req.on('data', (c) => {
        if (aborted) return;
        size += c.length;
        if (size > MAX_BODY) {
            // Answer once, then stop touching the response and drop the body.
            aborted = true;
            send(res, 413, 'application/json', '{"error":"body too large"}');
            req.destroy();
            return;
        }
        chunks.push(c);
    });
    req.on('error', () => {
        // destroyed after the oversized reply (or client went away); already answered
    });
    req.on('end', () => {
        if (aborted) return;
        let payload;
        try {
            payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        } catch (_) {
            return send(res, 400, 'application/json', '{"error":"invalid json"}');
        }
        if (typeof payload !== 'object' || payload === null || Array.isArray(payload)) {
            return send(res, 400, 'application/json', '{"error":"expected a payload object"}');
        }
        const state = streamState[kind];
        state.latest = payload;
        state.lastIngest = Date.now();
        state.live = true;
        broadcastStream(kind, (viewer) => viewer.key);
        send(res, 200, 'application/json', '{"ok":true}');
    });
}

const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);

    if (req.method === 'GET') {
        if (url.pathname === '/' || url.pathname === '/overlay' || url.pathname === '/f1') {
            return serveHtml(res, 'overlay');
        }
        if (url.pathname === '/pacing') {
            return serveHtml(res, 'pacing');
        }
        if (url.pathname.startsWith('/static/fonts/')) {
            return serveFont(res, path.basename(url.pathname));
        }
        if (url.pathname === '/sse/pacing') {
            const key = (url.searchParams.get('id') || '').trim().replace(/^#/, '');
            return openSse(res, 'pacing', key);
        }
        if (url.pathname === '/sse/f1') {
            return openSse(res, 'f1');
        }
        if (url.pathname === '/sse/rc') {
            return openSse(res, 'rc');
        }
        if (url.pathname === '/health') {
            const viewerCount = (name) => streamState[name].viewers.size;
            const age = (name) =>
                streamState[name].lastIngest ? Date.now() - streamState[name].lastIngest : null;
            const live = Object.keys(streamState).some(isLive);
            return send(
                res,
                200,
                'application/json',
                JSON.stringify({
                    status: 'ok',
                    mode: live ? 'live' : 'offline',
                    viewers: {
                        pacing: viewerCount('pacing'),
                        f1: viewerCount('f1'),
                        rc: viewerCount('rc'),
                    },
                    lastIngestAgoMs: {
                        pacing: age('pacing'),
                        f1: age('f1'),
                        rc: age('rc'),
                    },
                })
            );
        }
    }

    if (req.method === 'POST' && url.pathname === '/ingest/pacing') {
        return ingest(req, res, 'pacing');
    }
    if (req.method === 'POST' && url.pathname === '/ingest/f1') {
        return ingest(req, res, 'f1');
    }
    if (req.method === 'POST' && url.pathname === '/ingest/rc') {
        return ingest(req, res, 'rc');
    }

    send(res, 404, 'text/plain', 'not found');
});

server.listen(PORT, () => {
    console.log(
        `overlay broker listening on :${PORT} ` +
            `(auth: ${TOKEN ? 'on' : 'OFF (BROKER_ALLOW_NO_AUTH=1)'})`
    );
});
