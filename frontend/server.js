// Frontend server: serves the SPA and proxies /api + /ws to the Python backend.
const express = require('express');
const { createProxyMiddleware } = require('http-proxy-middleware');

const BACKEND = process.env.BACKEND_URL || 'http://localhost:8000';
const app = express();
const api = createProxyMiddleware({ target: BACKEND, changeOrigin: true });
const ws = createProxyMiddleware('/ws', { target: BACKEND, ws: true, changeOrigin: true });

app.use('/api', api);
app.use('/ws', ws);
app.use(express.static(__dirname + '/public'));

const server = app.listen(process.env.PORT || 3000, () => console.log('frontend on', process.env.PORT || 3000, '->', BACKEND));
server.on('upgrade', ws.upgrade);
