// Pin button injected into an OWA reading pane. Sets window.__gatorPinCtx when the user pins.
module.exports = String.raw`
(function() {
if (window.__gatorPinModule) return;
window.__gatorPinModule = true;

var SVG_NS = 'http://www.w3.org/2000/svg';
function buildSvg(spec){
  var svg = document.createElementNS(SVG_NS,'svg');
  svg.setAttribute('width',spec.w); svg.setAttribute('height',spec.h);
  svg.setAttribute('viewBox',spec.vb); if(spec.style) svg.setAttribute('style',spec.style);
  (spec.children||[]).forEach(function(c){
    var el=document.createElementNS(SVG_NS,c[0]); var a=c[1];
    for(var k in a){ if(a.hasOwnProperty(k)) el.setAttribute(k,a[k]); }
    svg.appendChild(el);
  });
  return svg;
}
function setIcon(el,spec){ while(el.firstChild) el.removeChild(el.firstChild); el.appendChild(buildSvg(spec)); }

var PIN_ICON = { w:14, h:14, vb:'0 0 24 24', children:[
  ['path',{ d:'M12 17v5', fill:'none', stroke:'white', 'stroke-width':2, 'stroke-linecap':'round', 'stroke-linejoin':'round' }],
  ['path',{ d:'M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z', fill:'white', stroke:'white', 'stroke-width':2, 'stroke-linecap':'round', 'stroke-linejoin':'round' }],
] };
var CHECK_ICON = { w:16, h:16, vb:'0 0 24 24', children:[
  ['polyline',{ points:'20 6 9 17 4 12', fill:'none', stroke:'white', 'stroke-width':3, 'stroke-linecap':'round', 'stroke-linejoin':'round' }],
] };
var GATOR_ICON = { w:16, h:16, vb:'0 0 26 26', style:'display:block', children:[
  ['rect',{ x:1,y:1,width:22,height:18,rx:5,fill:'#16a34a' }],
  ['polygon',{ points:'4,19 2,24 9,19', fill:'#16a34a' }],
  ['circle',{ cx:8.5,cy:7.5,r:2.2,fill:'white' }],['circle',{ cx:8.5,cy:7.5,r:1.1,fill:'#052e16' }],
  ['circle',{ cx:17.5,cy:7.5,r:2.2,fill:'white' }],['circle',{ cx:17.5,cy:7.5,r:1.1,fill:'#052e16' }],
  ['rect',{ x:5,y:12,width:16,height:5,rx:2.5,fill:'#15803d' }],
  ['rect',{ x:8,y:11,width:2,height:2.5,rx:0.6,fill:'white' }],['rect',{ x:12,y:11,width:2,height:2.5,rx:0.6,fill:'white' }],['rect',{ x:16,y:11,width:2,height:2.5,rx:0.6,fill:'white' }],
] };

var OUTLOOK_BTN_SIZE = 26;

// Context: OWA has REAL URL routing. Read the active conversation from the
// selected list row (authoritative) or the URL (/mail/<folder>/id/<convid>).
var currentCtx = { id:null, label:null, kind:'email' };
window.__gatorCurrentCtx = currentCtx;
window.__gatorSetCtx = function(ctx){ currentCtx = ctx; window.__gatorCurrentCtx = ctx; };

function readOutlookCtx(){
  var messageId = null, convId = null, label = null;

  // PRIMARY: the URL always contains the specific open message id.
  // /mail/<folder>/id/<messageId> — this is a real Graph-compatible immutable
  // message id that GET /me/messages/{id} accepts directly. Always prefer this
  // over data-convid (which is a conversationId — Graph rejects it with 400
  // "ConversationId isn't supported in this operation" and forces a fallback
  // that returns the NEWEST message in the thread, not the pinned one).
  var urlMatch = new RegExp('/mail/[^/]+/id/([^/?#]+)').exec(location.href);
  if (urlMatch) {
    try { messageId = decodeURIComponent(urlMatch[1]); } catch(e) { messageId = urlMatch[1]; }
  }

  // SECONDARY: data-convid from the selected list row. Keep as conversation_id
  // for context (the agent can use it for thread-level operations) but do NOT
  // use it as the pin id — it causes the wrong-email-returned bug.
  var sel = document.querySelector('[role="option"][aria-selected="true"][data-convid]');
  if (sel) {
    convId = sel.getAttribute('data-convid');
    if (!messageId) label = (sel.getAttribute('aria-label')||'').split(',')[0].trim();
  }

  // Subject from the reading pane heading — best label source.
  var rp = document.querySelector('[aria-label="Reading Pane"]');
  if (rp) {
    var h = rp.querySelector('[role="heading"]');
    if (h) {
      var raw = (h.firstElementChild && h.firstElementChild.textContent) || h.textContent || '';
      raw = raw.replace(/\s+/g, ' ').trim();
      raw = raw.replace(/\s*(Summarize this email|AMD General|Confidential).*$/i, '').trim();
      if (raw) label = raw.slice(0, 80);
    }
  }

  var id = messageId || convId;
  return { id:id, messageId:messageId, convId:convId, label:(label||'Email'), kind:'email' };
}

function buildBtn(id, tooltip, onClick, iconSpec){
  var s = OUTLOOK_BTN_SIZE;
  var btn = document.createElement('button');
  if (id) btn.id = id;
  btn.title = tooltip; btn.type = 'button';
  btn.style.cssText = 'display:inline-flex;align-items:center;justify-content:center;width:'+s+'px;height:'+s+'px;border:0;border-radius:50%;background:#1f6f3f;cursor:pointer;flex-shrink:0;transition:background .15s,transform .1s;padding:0;overflow:hidden;vertical-align:middle;box-sizing:border-box;margin-left:6px;z-index:9999';
  setIcon(btn, iconSpec);
  btn.onmouseenter=function(){ btn.style.background='#2a8a4f'; };
  btn.onmouseleave=function(){ btn.style.background='#1f6f3f'; };
  btn.onmousedown=function(){ btn.style.transform='scale(0.9)'; };
  btn.onmouseup=function(){ btn.style.transform='scale(1)'; };
  btn.onclick=function(e){ e.preventDefault(); e.stopPropagation(); onClick(btn); };
  return btn;
}

function headerClick(b){
  var ctx = readOutlookCtx();
  currentCtx = ctx; window.__gatorCurrentCtx = ctx;
  if (!ctx.id) return;
  window.__gatorPinCtx = {
    channel: ctx.id, id: ctx.id, thread_ts:null,
    label: ctx.label||ctx.id, kind:'email', ts:null,
    // Pass both ids so the backend has the conversation_id for thread-level
    // lookups without having to re-derive it from the message.
    conversation_id: ctx.convId || null,
  };
  setIcon(b, CHECK_ICON); b.style.background='#0a4a2a';
  setTimeout(function(){ setIcon(b, PIN_ICON); b.style.background='#1f6f3f'; }, 1200);
}

// ONE STABLE HOME: a dedicated pin+hide/show ROW inserted into the open
// message's own body block, in the roomy gap BELOW the To/Cc recipient header
// and ABOVE the message body. OWA's per-message action cluster (Reply / ΓÇª /
// More items) is dense and cramped; this band is the calmest, most stable
// surface ΓÇö full message width, always present for an open message, and it
// doesn't fight OWA's toolbar re-renders.
//
// Anchor: the message-body element ([aria-label="Message body"] /
// [id^="UniqueMessageBody"] / div[role="document"]). We climb to the body's
// block wrapper (the child that sits directly under the header) and insert our
// row as that wrapper's previous sibling.
function findBodyWrapper(){
  var rp = document.querySelector('[aria-label="Reading Pane"]');
  if (!rp) return null;
  var body = rp.querySelector('[aria-label="Message body"], [id^="UniqueMessageBody"], div[role="document"]');
  if (!body) return null;
  var br = body.getBoundingClientRect();
  if (!(br.width > 0 && br.top >= 0 && br.top < 2000)) return null;
  // Climb while the parent starts at (roughly) the same top as the body ΓÇö i.e.
  // the parent is still just the body block. Stop once the parent extends above
  // the body (that parent also holds the subject/recipient header): the current
  // node is then the body block, and inserting before it lands in the gap.
  var wrapper = body;
  var bodyTop = br.top;
  for (var i=0; i<5 && wrapper.parentElement && wrapper.parentElement !== rp; i++){
    var p = wrapper.parentElement.getBoundingClientRect();
    if (p.top < bodyTop - 30) break;
    wrapper = wrapper.parentElement;
  }
  return (wrapper && wrapper.parentElement) ? wrapper : null;
}
function scanHeader(){
  var wrapper = findBodyWrapper();
  if (!wrapper) return;
  var parent = wrapper.parentElement;
  var existing = document.getElementById('__gator_pin_row');
  // Already present and sitting right before the body wrapper? Nothing to do.
  // DOCUMENT_POSITION_FOLLOWING => the wrapper comes after our row.
  if (existing && existing.parentNode === parent &&
      (existing.compareDocumentPosition(wrapper) & Node.DOCUMENT_POSITION_FOLLOWING)) {
    return;
  }
  document.querySelectorAll('#__gator_pin_row').forEach(function(el){ el.remove(); });

  var ctx = readOutlookCtx();
  var row = document.createElement('div');
  row.id = '__gator_pin_row';
  // Right-aligned so the buttons line up with the reply / more-actions / date
  // cluster above them (an "actions" column) and keep the message's left edge clean.
  row.style.cssText = 'display:flex;align-items:center;justify-content:flex-end;gap:6px;padding:4px 6px;margin:2px 0';

  var pin = buildBtn('__gator_pin_header', 'Pin to Gator: '+(ctx.label||''), headerClick, PIN_ICON);
  pin.style.marginLeft = '0';               // row uses gap; no per-button margin

  row.appendChild(pin);
  parent.insertBefore(row, wrapper);        // sit ABOVE the message body

  // Keep context fresh.
  if (ctx.id && ctx.id !== currentCtx.id) { currentCtx = ctx; window.__gatorCurrentCtx = ctx; window.__gatorPinCtx = null; }
}

function scanAll(){ scanHeader(); }
var scanQueued = false;
var obs = new MutationObserver(function(){ if(scanQueued) return; scanQueued=true; requestAnimationFrame(function(){ scanQueued=false; scanAll(); }); });
obs.observe(document.body, { childList:true, subtree:true });
setInterval(scanAll, 2000);
setTimeout(scanAll, 500);
})();
`;
