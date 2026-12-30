export function dashboard() {
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>eft</title>
<style>
:root{color-scheme:dark;--bg:#0e1014;--card:#171a21;--line:#282d38;--fg:#e8eaf0;--muted:#9aa1b2;--accent:#7aa2ff;--ok:#58d68d;--bad:#ff6b81}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:18px 24px;border-bottom:1px solid var(--line);position:sticky;top:0;background:rgba(14,16,20,.92);backdrop-filter:blur(12px);z-index:2}
h1{font-size:18px;margin:0;letter-spacing:.02em}small{color:var(--muted)}main{max-width:1180px;margin:0 auto;padding:24px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}.card .k{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.07em}.card .v{font-size:26px;font-weight:650;margin-top:4px}
.actions{display:flex;gap:8px;flex-wrap:wrap}button{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:9px;padding:8px 13px;cursor:pointer;font:inherit}button:hover{border-color:var(--accent)}
button.primary{background:var(--accent);color:#0b1020;border-color:var(--accent);font-weight:650}button:disabled{opacity:.5;cursor:wait}
.layout{display:grid;grid-template-columns:1.1fr .9fr;gap:16px}@media(max-width:900px){.layout{grid-template-columns:1fr}}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:16px}h2{font-size:14px;margin:0 0 12px;letter-spacing:.03em}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:7px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--muted);font-weight:500}
.badge{display:inline-block;padding:2px 7px;border-radius:99px;background:#222838;font-size:11px;color:var(--muted)}.badge.bad{color:var(--bad)}.badge.ok{color:var(--ok)}
pre{white-space:pre-wrap;word-break:break-word;max-height:260px;overflow:auto;margin:0;color:#cfd4e2;font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace}
.msg{color:var(--muted);font-size:12px}.warn{border:1px solid var(--bad);color:var(--bad);border-radius:12px;padding:12px 16px;margin-bottom:12px}.row{display:flex;align-items:center;justify-content:space-between;gap:10px}
</style></head><body>
<header><div><h1>eft</h1><small>private automation dashboard</small></div>
<div class="actions"><button id="runDaily">Run daily</button><button id="runApply">Apply batch</button><button class="primary" id="runAll">Run all</button></div></header>
<main><div id="problems" class="warn" hidden></div><div id="msg" class="msg">Loading…</div><div class="grid" id="stats"></div>
<div class="layout"><section><div class="row"><h2>Recent applications</h2><span class="badge" id="gen"></span></div><div style="overflow:auto"><table id="apps"><thead><tr><th>Date</th><th>Company</th><th>Role</th><th>Outcome</th></tr></thead><tbody></tbody></table></div></section>
<section><h2>Recent replies</h2><div style="overflow:auto"><table id="replies"><thead><tr><th>Date</th><th>Type</th><th>Subject</th></tr></thead><tbody></tbody></table></div></section></div>
<section><h2>Today</h2><pre id="today"></pre></section>
<section><h2>Feedback requests</h2><pre id="feedback"></pre></section>
<section><h2>Replies report</h2><pre id="repliesmd"></pre></section>
<section><h2>Learning</h2><pre id="learning"></pre></section></main>
<script>
const $=id=>document.getElementById(id), esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function stat(k,v){return '<div class="card"><div class="k">'+esc(k)+'</div><div class="v">'+esc(v)+'</div></div>'}
function badge(x){const c=x==="failure"||x==="rejection"?"bad":x==="success"||x==="interview"||x==="offer"?"ok":"";return '<span class="badge '+c+'">'+esc(x)+'</span>'}
async function load(){try{const r=await fetch('/api/overview');if(!r.ok)throw new Error('HTTP '+r.status);const d=await r.json();const s=d.summary||{};
$('stats').innerHTML=[stat('Applications',s.applications_total??0),stat('Today',s.applications_today??0),stat('Shortlist',s.shortlist_total??0),stat('Replies',Object.values(s.replies||{}).reduce((a,b)=>a+b,0)),stat('Rejections',(s.replies||{}).rejection||0),stat('Open',(s.outcomes||{}).open||0),stat('Last run',s.last_run?(s.last_run.ok?'ok':'failed'):'—')].join('');
const warnings=[...(d.run_problems||[]),...(s.check_sends||[]).map(c=>(c.state==='sent'?'Sent but missing from the database: ':'May or may not have been sent, check by hand: ')+(c.company?c.company+', '+c.title:c.job)+(c.at?' ('+c.at.slice(0,10)+')':''))];
$('problems').hidden=!warnings.length;$('problems').innerHTML=warnings.map(w=>'<div>'+esc(w)+'</div>').join('');
$('gen').textContent=s.generated_at?new Date(s.generated_at).toLocaleString():'';
$('apps').querySelector('tbody').innerHTML=(s.recent_applications||[]).map(a=>'<tr><td>'+esc(a.applied_on)+'</td><td>'+esc(a.company)+'</td><td>'+esc(a.title)+'</td><td>'+badge(a.outcome)+'</td></tr>').join('')||'<tr><td colspan="4">No applications</td></tr>';
$('replies').querySelector('tbody').innerHTML=(s.recent_replies||[]).map(v=>'<tr><td>'+esc(v.received)+'</td><td>'+badge(v.kind)+'</td><td>'+esc(v.subject)+'</td></tr>').join('')||'<tr><td colspan="3">No replies</td></tr>';
const reports=d.reports||{};$('today').textContent=reports.today||'No report yet.';$('feedback').textContent=reports.feedback_requests||'No feedback requests yet.';$('repliesmd').textContent=reports.replies||'No replies report yet.';$('learning').textContent=reports.learning||'No learning report yet.';$('msg').textContent='Ready.';
}catch(e){$('msg').textContent='Error: '+e.message}}
async function run(mode,btn){btn.disabled=true;$('msg').textContent='Starting '+mode+'…';try{const r=await fetch('/api/run?mode='+mode,{method:'POST'});const d=await r.json();$('msg').textContent=d.message||('Started: '+(d.status||'ok'));setTimeout(load,4000)}catch(e){$('msg').textContent='Error: '+e.message}finally{btn.disabled=false}}
$('runDaily').onclick=e=>run('daily',e.target);$('runApply').onclick=e=>run('apply',e.target);$('runAll').onclick=e=>run('all',e.target);load();setInterval(load,30000);
</script></body></html>`;
}
