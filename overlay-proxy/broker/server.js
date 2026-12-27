#!/usr/bin/env node
/**
 * Always-on Code 69 pacing overlay broker.
 *
 * Serves the driver pacing page and fans out per-driver SSE state that the
 * local bot pushes to /ingest/pacing (the bot is behind race control's NAT,
 * so it dials out).  Viewers load the page from here once; the stream then
 * survives bot restarts:
 *
 *  - page loads before the bot runs   -> demo scenario streams immediately
 *  - bot starts / restarts            -> first ingest flips streams to live,
 *                                        last state replays on new connects
 *  - bot dies mid-stream              -> falls back to demo after BROKER_STALE_MS
 *
 * Viewer SSE connections never see an error, so EventSource keeps the same
 * socket open indefinitely.
 *
 * Env:
 *   BROKER_PORT         HTTP port (default 8080)
 *   BROKER_TOKEN        shared secret required on x-broker-token (required
 *                       unless BROKER_ALLOW_NO_AUTH=1 for local development)
 *   BROKER_ALLOW_NO_AUTH set to 1 to run with an unauthenticated ingest (dev)
 *   BROKER_STALE_MS     no ingest for this long -> demo mode (default 5000)
 *   BROKER_DEMO_STEP_MS ms between demo state changes (default 500)
 */
'use strict';

const http = require('http');
const fs = require('fs');
const path = require('path');

const PORT = parseInt(process.env.BROKER_PORT || '8080', 10);
const TOKEN = process.env.BROKER_TOKEN || '';
const STALE_MS = parseInt(process.env.BROKER_STALE_MS || '5000', 10);
const DEMO_STEP_MS = parseInt(process.env.BROKER_DEMO_STEP_MS || '500', 10);
const MAX_BODY = 256 * 1024;

if (!TOKEN && process.env.BROKER_ALLOW_NO_AUTH !== '1') {
    console.error(
        'BROKER_TOKEN is not set; the ingest endpoint would be writable by ' +
            'anyone. Set BROKER_TOKEN, or BROKER_ALLOW_NO_AUTH=1 for local dev.'
    );
    process.exit(1);
}

const PUBLIC_DIR = path.join(__dirname, 'public');
const DEMO_FILE = path.join(__dirname, 'demo_states.json');
// In the Docker image pacing.html is copied under public/; when running
// straight from the repo, fall back to the canonical source copy.
const PACING_HTML_CANDIDATES = [
    path.join(PUBLIC_DIR, 'pacing.html'),
    path.join(__dirname, '..', '..', 'modules', 'flet_pages', 'overlays', 'pacing.html'),
];

// ---- state ---------------------------------------------------------------- //

let demoStates = [];
// A valid active payload used when a demo viewer's ID is not in the canned
// scenario. This keeps arbitrary real car/UserID URLs visible while offline.
let demoFallback = null;
function loadDemo() {
    demoFallback = null;
    try {
        demoStates = JSON.parse(fs.readFileSync(DEMO_FILE, 'utf8'));
        for (const snap of demoStates) {
            const entry = Object.entries(snap).find(([key, payload]) =>
                !key.startsWith('_') && payload && payload.active
            );
            if (entry) {
                demoFallback = entry[1];
                break;
            }
        }
        console.log(`demo: ${demoStates.length} frames loaded`);
    } catch (err) {
        demoStates = [];
        console.log(`demo states unavailable (${err.code || err.message})`);
    }
}
loadDemo();
if (fs.existsSync(DEMO_FILE)) {
    fs.watchFile(DEMO_FILE, { interval: 2000 }, loadDemo);
}

let latest = {}; // driver key -> per-driver payload
let lastIngest = 0; // Date.now() of last accepted ingest
let demoIdx = 0;
const viewers = new Set(); // { res, key }

function isLive() {
    return lastIngest > 0 && Date.now() - lastIngest <= STALE_MS;
}

function currentSnapshot() {
    if (isLive()) return latest;
    if (!demoStates.length) return {};
    return demoStates[demoIdx % demoStates.length] || {};
}

function payloadFor(key) {
    const snap = currentSnapshot();
    if (key && snap[key]) return snap[key];
    // Demo is for showing instructions while the bot is offline, so unknown
    // IDs still get a canned active view. Live mode stays blank for them.
    if (!isLive() && demoFallback) return demoFallback;
    return { active: false };
}

function broadcast() {
    for (const v of viewers) {
        try {
            v.res.write(`data: ${JSON.stringify(payloadFor(v.key))}\n\n`);
        } catch (_) {
            // dead socket; the close handler removes it
        }
    }
}

// Demo mode advances on its own clock; live mode advances on ingest.
setInterval(() => {
    if (!isLive() && demoStates.length) {
        demoIdx += 1;
        broadcast();
    }
}, DEMO_STEP_MS);

// Keepalive comments so proxies never idle out a viewer connection.
setInterval(() => {
    for (const v of viewers) {
        try {
            v.res.write(': ping\n\n');
        } catch (_) {}
    }
}, 15000);

// ---- server --------------------------------------------------------------- //

function send(res, code, type, body) {
    res.writeHead(code, { 'Content-Type': type, 'Access-Control-Allow-Origin': '*' });
    res.end(body);
}

function servePacingPage(res) {
    const file = PACING_HTML_CANDIDATES.find((p) => fs.existsSync(p));
    if (!file) return send(res, 500, 'text/plain', 'pacing.html missing');
    fs.readFile(file, (err, data) => {
        if (err) return send(res, 500, 'text/plain', 'pacing.html missing');
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-cache' });
        res.end(data);
    });
}

function openSse(res, key) {
    res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
        'Access-Control-Allow-Origin': '*',
    });
    const viewer = { res, key };
    viewers.add(viewer);
    // Replay the current state immediately so late-joining tabs sync up.
    res.write(`data: ${JSON.stringify(payloadFor(key))}\n\n`);
    res.on('close', () => viewers.delete(viewer));
}

function ingest(req, res) {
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
        let snap;
        try {
            snap = JSON.parse(Buffer.concat(chunks).toString('utf8'));
        } catch (err) {
            return send(res, 400, 'application/json', '{"error":"invalid json"}');
        }
        if (typeof snap !== 'object' || snap === null || Array.isArray(snap)) {
            return send(res, 400, 'application/json', '{"error":"expected a snapshot object"}');
        }
        latest = snap;
        lastIngest = Date.now();
        broadcast();
        send(res, 200, 'application/json', '{"ok":true}');
    });
}

const server = http.createServer((req, res) => {
    const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`);
    if (req.method === 'GET' && (url.pathname === '/pacing' || url.pathname === '/')) {
        return servePacingPage(res);
    }
    if (req.method === 'GET' && url.pathname === '/sse/pacing') {
        const key = (url.searchParams.get('id') || '').trim().replace(/^#/, '');
        return openSse(res, key);
    }
    if (req.method === 'POST' && url.pathname === '/ingest/pacing') {
        return ingest(req, res);
    }
    if (req.method === 'GET' && url.pathname === '/health') {
        const body = JSON.stringify({
            status: 'ok',
            mode: isLive() ? 'live' : 'demo',
            viewers: viewers.size,
            lastIngestAgoMs: lastIngest ? Date.now() - lastIngest : null,
        });
        return send(res, 200, 'application/json', body);
    }
    send(res, 404, 'text/plain', 'not found');
});

server.listen(PORT, () => {
    console.log(`pacing broker listening on :${PORT} (auth: ${TOKEN ? 'on' : 'off'})`);
});
