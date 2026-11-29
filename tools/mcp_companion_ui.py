"""Local assets for workstation pairing and explicit connector consent."""
from html import escape

CSS = """
:root{color-scheme:dark;font:16px/1.5 Inter,system-ui,sans-serif;color:#ecf3ff;background:#0a1321}
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(ellipse at 50% 0,#122c40,transparent 55%)}
header{display:flex;align-items:center;gap:12px;padding:16px clamp(16px,5vw,56px);background:#0c1726;border-bottom:1px solid #25374b}
header strong{letter-spacing:.02em}header small{border-left:1px solid #40536b;padding-left:12px}.brand,.feature-icon{display:grid;place-items:center;color:#66ded4}
main{max-width:620px;margin:clamp(24px,7vh,72px) auto;padding:0 16px 32px}
article{background:#111f32;border:1px solid #30455e;border-radius:18px;padding:clamp(18px,5vw,36px);box-shadow:0 16px 48px #040b152b}
.feature-icon{width:46px;height:46px;background:#14343e;border:1px solid #28545d;border-radius:12px;margin-bottom:14px}
h1{font-size:clamp(1.4rem,4vw,1.9rem);line-height:1.2;margin:0 0 16px;overflow-wrap:anywhere}p,small{color:#b4c5d9}code{overflow-wrap:anywhere}label,legend{font-weight:550}
label{display:block;margin:18px 0 6px}input[type=password]{width:100%;padding:11px;border-radius:8px;border:1px solid #516781;background:#0a1626;color:inherit;font:inherit}
button{font:inherit;font-weight:600;cursor:pointer;color:#082626;background:#68e0d4;border:1px solid transparent;border-radius:8px;padding:9px 16px}
button.secondary{background:transparent;border-color:#425673;color:#dfeafa}button:disabled{opacity:.55}button:focus-visible,a:focus-visible,input:focus-visible,summary:focus-visible{outline:3px solid #8ad4ff;outline-offset:3px}
.actions,.command{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:16px}.command{background:#0a1626;border:1px solid #30445b;padding:10px 12px;border-radius:8px;justify-content:space-between}
.command button{font-size:.82rem;padding:5px 10px}.check-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(190px,100%),1fr));gap:8px}
fieldset{border:0;padding:0;min-width:0;margin:18px 0}fieldset legend{margin-bottom:9px}.check-grid label{display:flex;align-items:center;gap:8px;padding:8px 10px;margin:0;background:#10263a;border-radius:7px;overflow-wrap:anywhere}
input[type=checkbox]{accent-color:#55dbd0;flex-shrink:0}.tool-list{display:flex;flex-wrap:wrap;list-style:none;gap:6px;padding:0}.provider-link{color:#75e3db;text-underline-offset:3px}.tool-list li{background:#0c1828;border:1px solid #30445b;border-radius:6px;padding:4px 9px;font: .86rem/1.5 ui-monospace,monospace;overflow-wrap:anywhere;max-width:100%}
#paired{border-left:3px solid #55dbd0;padding-left:14px;margin-bottom:18px}#paired p{margin:0 0 8px}#feedback:empty{display:none}#feedback{color:#f6d697}details{margin:12px 0}summary{cursor:pointer;color:#bfd0e4}small{display:block}[hidden]{display:none!important}

"""

JS = """
const store = 'boss.workstation.pair.v1';
const form = document.querySelector('#pair');
const consent = document.querySelector('#consent');
const feedback = document.querySelector('#feedback');
const paired = document.querySelector('#paired');
const name = document.body.dataset.connector;
let browserKey = '';
function message(text) { feedback.textContent = text; }
async function request(path, body) {
  const response = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok) throw Error(data.error || 'Request failed.');
  return data;
}
async function refresh() {
  browserKey = localStorage.getItem(store) || '';
  const state = browserKey ? await request('/pair/status', {browserKey}) : {connectors:[]};
  const ok = name ? state.connectors.includes(name) : state.connectors.length > 0;
  form.hidden = ok;
  paired.hidden = !ok;
  if (ok) paired.querySelector('span').textContent = 'Paired for ' + state.connectors.join(', ') + '.';
  if (consent) { consent.hidden = !ok; consent.elements.paired_session.value = ok ? browserKey : ''; }
}
form.addEventListener('submit', async e => {
  e.preventDefault();
  const choices = Array.from(form.querySelectorAll('input:checked'), input => input.value);
  if (!choices.length || (name && !choices.includes(name))) { message('Select the connector you want to use.'); return; }
  try {
    const data = await request('/pair/claim', {code:form.elements.code.value.trim(), connectors:choices});
    form.elements.code.value = '';
    localStorage.setItem(store, data.browserKey);
    message(''); await refresh();
  } catch (err) { message(err.message); }
});
document.querySelector('#copy').onclick = async () => {
  try { await navigator.clipboard.writeText('boss mcp pair --copy'); message('Command copied. Run it in your workstation terminal.'); }
  catch { message('Select the command and copy it manually.'); }
};
document.querySelector('#unpair').onclick = async () => {
  try { await request('/pair/forget', {browserKey}); localStorage.removeItem(store); await refresh(); }
  catch (err) { message(err.message); }
};
refresh().catch(() => message('Allow site storage in this browser to pair your workstation.'));
"""

def icon(path):
    return (f'<svg width="24" height="24" viewBox="0 0 24 24" aria-hidden="true" fill="none" '
            f'stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
            f'<path d="{path}"/></svg>')


def page(title, content, connector="", paired=False):
    script = '<script src="/companion.js" defer></script>' if paired else ""
    brand = icon("m12 2 9 5v10l-9 5-9-5V7z M3 7l9 5 9-5 M12 12v10")
    device = icon("M3 4h18v13H3z M8 21h8 M12 17v4")
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>{escape(title)} · BOSS</title>'
            f'<link rel="stylesheet" href="/companion.css">{script}</head><body data-connector="{escape(connector)}">'
            f'<header><span class="brand">{brand}</span><strong>BOSS</strong><small>Workstation companion</small></header>'
            f'<main><article><span class="feature-icon">{device}</span><h1>{escape(title)}</h1>{content}</article></main></body></html>')

def pair_form(connectors):
    choices = "".join(f'<label><input type="checkbox" value="{escape(name)}" checked> {escape(name)}</label>'
                      for name in connectors)
    return ('<div id="paired" hidden><p><span></span></p><button type="button" id="unpair" class="secondary">'
            'Forget this browser</button></div><form id="pair"><p>Run this command on your workstation. '
            'It copies a one-time code to your clipboard.</p><div class="command"><code>boss mcp pair --copy</code>'
            '<button id="copy" type="button" class="secondary">Copy command</button></div>'
            '<label for="code">Workstation pairing code</label><input id="code" name="code" type="password" required '
            'autocomplete="off"><fieldset><legend>Connectors for this browser</legend><div class="check-grid">' + choices +
            '</div></fieldset><button>Pair browser</button></form><p id="feedback" role="status" aria-live="polite"></p>'
            '<noscript>Enable JavaScript to pair this browser.</noscript>')
