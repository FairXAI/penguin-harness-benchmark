// Transparent per-trial transport timer. Only numerical usage and elapsed time reach the log.
const http = require('node:http');
const https = require('node:https');
const fs = require('node:fs');
const { StringDecoder } = require('node:string_decoder');
const { performance } = require('node:perf_hooks');
const [upstream, logPath, readyFile] = process.argv.slice(2);
const base = new URL(upstream);
if (base.protocol !== 'https:') throw new Error('HTTPS upstream required');
const prefix = base.pathname.replace(/\/$/, '');
let sequence = 0;
function record(row) {
  fs.appendFileSync(logPath, JSON.stringify(row) + '\n', { mode: 0o644 });
}
function numericUsage(item, old) {
  const u = item.response?.usage || item.message?.usage || item.usage;
  if (!u) return old;
  if (item.type?.startsWith('response.') || u.input_tokens_details) {
    const input = u.input_tokens;
    const cached = u.input_tokens_details?.cached_tokens;
    if ([input, cached, u.output_tokens].every(Number.isFinite))
      return {uncached_in:input-cached, cached_in:cached, output:u.output_tokens};
  } else {
    const next = {...old};
    if (Number.isFinite(u.input_tokens)) next.uncached_in = u.input_tokens + (u.cache_creation_input_tokens || 0);
    if (Number.isFinite(u.cache_read_input_tokens)) next.cached_in = u.cache_read_input_tokens;
    if (Number.isFinite(u.output_tokens)) next.output = u.output_tokens;
    return next;
  }
  return old;
}
const server = http.createServer((req, res) => {
  if (!req.url.startsWith(prefix + '/') || req.url.startsWith('//')) {
    res.writeHead(404).end(); return;
  }
  const modelCall = req.method === 'POST' && /\/(responses|messages|chat\/completions)\/?$/.test(req.url.split('?')[0]);
  const id = process.pid + ':' + ++sequence;
  const start = performance.now();
  let closed = false, usage = {}, status = 0;
  if (modelCall) record({id,event:'start',unix_ms:Date.now()});
  function end(event) {
    if (!closed && modelCall) record({id,event,status,elapsed_ms:performance.now()-start,usage});
    closed = true;
  }
  const headers = {...req.headers, host:base.host, 'accept-encoding':'identity'};
  delete headers.connection;
  const out = https.request({hostname:base.hostname, port:base.port || 443, method:req.method, path:req.url, headers}, incoming => {
    status=incoming.statusCode;
    res.writeHead(status, incoming.headers);
    let rest='';
    const decoder=new StringDecoder('utf8');
    const sse=String(incoming.headers['content-type']).includes('text/event-stream');
    const parse=line=>{try{usage=numericUsage(JSON.parse(line),usage);}catch{}};
    if (modelCall) incoming.on('data', buf => {
      rest+=decoder.write(buf);
      if (sse) {
        const lines=rest.split('\n');rest=lines.pop();
        for(const line of lines) if(line.startsWith('data:')) parse(line.slice(5).trim());
      }
      if(rest.length>2*1024*1024) rest='';
    });
    incoming.on('end',()=>{rest+=decoder.end(); if(!sse) parse(rest); else if(rest.startsWith('data:')) parse(rest.slice(5));end('finish');});
    incoming.on('error',()=>{end('error');res.destroy();});
    incoming.pipe(res);
  });
  res.on('close',()=>{if(!res.writableEnded){out.destroy();end('error');}});
  out.on('error',()=>{end('error');if(!res.headersSent) res.writeHead(502);res.end();});
  req.pipe(out);
});
server.listen(0,'127.0.0.1',()=>fs.writeFileSync(readyFile,String(server.address().port),{mode:0o600}));
