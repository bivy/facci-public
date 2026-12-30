// What every part of the executor's page shares: its look, its words, and the reading of its data. No part needs more
// than its own `src`, so each works alone in any page that loads parts.js. A page may set the custom properties of a part.

const look = new CSSStyleSheet();
look.replaceSync(`
:host{--panel:light-dark(#fff,#161b22);--panel-2:light-dark(#f0f2f5,#1d232c);--line:light-dark(#e2e5ea,#29303a);
--text:light-dark(#15191f,#e6e9ee);--muted:light-dark(#626b77,#9aa3af);--faint:light-dark(#8f97a2,#6b7480);
--green:light-dark(#17803f,#4cc47e);--green-bg:light-dark(#e2f4e8,#143021);--amber:light-dark(#a35f00,#f2a93b);--amber-bg:light-dark(#fcefd8,#34270f);
--red:light-dark(#c4302b,#f27470);--red-bg:light-dark(#fbe4e3,#3b1918);--blue:light-dark(#1f5fcf,#6c9ef7);--blue-bg:light-dark(#e3ecfc,#15253f);
--violet:light-dark(#6b4bd8,#a48cff);--violet-bg:light-dark(#ece7fc,#251f3d);--grey:light-dark(#5d6570,#a0a8b3);--grey-bg:light-dark(#eceef1,#252b34);
--c1:light-dark(#2f6fde,#5b93f5);--c2:light-dark(#12a3a3,#2cc2c2);--c4:light-dark(#7a5af0,#9c84ff);
display:block;font:14px/1.45 -apple-system,system-ui,sans-serif;color:var(--text)}
:host([hidden]){display:none}
*{box-sizing:border-box}
button,input{font:inherit;color:inherit}
button{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:4px 11px;font-size:13px;cursor:pointer;white-space:nowrap}
button:hover{background:var(--panel-2)}button:disabled{opacity:.45;cursor:default}
:focus-visible{outline:2px solid var(--blue);outline-offset:1px}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
h2{margin:0 0 4px;font-size:16px}h2 .m{font-weight:400;font-size:13px}h3{font-size:14px;margin:18px 0 4px}h3:first-child{margin-top:0}
.m{color:var(--muted)}.s{font-size:12.5px}.num{font-variant-numeric:tabular-nums}.r{text-align:right}.err{color:var(--red)}.amber{color:var(--amber);font-weight:600}
.none{padding:9px 0;border-top:1px solid var(--line);font-size:13px;color:var(--muted)}
.top{display:flex;justify-content:space-between;gap:10px 16px;flex-wrap:wrap;align-items:flex-start}
.st{display:flex;align-items:center;gap:9px;font-size:19px;font-weight:700}
.dot{width:10px;height:10px;border-radius:50%;background:var(--green);flex:none}.dot.paused{background:var(--amber)}.dot.stopped{background:var(--red)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.seg button{border:0;border-radius:0;padding:6px 13px}.seg button+button{border-left:1px solid var(--line)}.seg button[aria-pressed=true]{background:var(--blue);color:var(--panel);font-weight:600}
.pill{display:inline-block;font-size:12px;line-height:16px;padding:2px 9px;border-radius:10px;background:var(--grey-bg);color:var(--grey);overflow-wrap:anywhere}
.pill.free,.pill.ok{background:var(--green-bg);color:var(--green)}.pill.busy{background:var(--blue-bg);color:var(--blue)}
.pill.wait{background:var(--amber-bg);color:var(--amber);font-weight:600}.pill.bad{background:var(--red-bg);color:var(--red);font-weight:600}
.tg{display:inline-block;height:20px;padding:0 7px;border-radius:6px;font:600 12px/20px -apple-system,system-ui,sans-serif;background:var(--grey-bg);color:var(--grey);max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:middle}
.tg.ticket{color:var(--violet);background:var(--violet-bg)}.tg.pull-request{color:var(--blue);background:var(--blue-bg)}.tg.project{color:var(--amber);background:var(--amber-bg)}
.strip{display:flex;flex-wrap:wrap;gap:12px 24px}
.mtr{flex:1 1 230px;min-width:0;display:flex;flex-direction:column;gap:6px}
.mh{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:0 8px}.mh b{font-weight:600;margin-right:2px}.mh .m{font-size:12px}
.tr{position:relative;height:8px;border-radius:4px;background:var(--grey-bg)}.tr i{display:block;height:8px;border-radius:4px;background:var(--blue)}
.tr i.over{background:var(--amber)}.tr i.red{background:var(--red)}.tr u{position:absolute;top:-2px;width:2px;height:12px;background:var(--muted)}
.pills{flex:1 1 100%;display:flex;flex-wrap:wrap;gap:6px 8px;padding-top:10px;border-top:1px solid var(--line)}
.why{flex:1 1 100%;font-size:13px;color:var(--muted)}
.jr{border-top:1px solid var(--line);padding:9px 0;display:flex;flex-direction:column;gap:4px;cursor:pointer}
.jl{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;min-width:0}.jl>*{min-width:0}.jl .t{margin-left:auto;font-size:12.5px;color:var(--muted)}
.jr .tr,.jr .tr i{height:6px;border-radius:3px}.child{margin-left:20px}
.name{border:0;background:none;padding:0;font-size:inherit;font-weight:600;white-space:normal;text-align:left;overflow-wrap:anywhere;border-radius:3px}.name:hover{background:none}
.jr:hover .name,tr:hover .name{text-decoration:underline}
.warn::before{content:"";display:inline-block;width:8px;height:8px;border-radius:2px;background:var(--amber);margin-right:6px}
.warn.bad::before{background:var(--red);border-radius:50%}
.open{background:var(--panel-2);border-radius:8px;padding:14px;margin-bottom:12px;white-space:normal}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:16px 26px}.cols>*{min-width:0}.lab{font-weight:600;font-size:12.5px;margin-bottom:6px}
.lab.next{margin-top:16px}.kv{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 14px;font-size:13px}.kv>*{min-width:0;overflow-wrap:anywhere}
.act{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px;align-items:center}
pre{font:12px/1.5 ui-monospace,Menlo,monospace;white-space:pre-wrap;overflow-wrap:anywhere;max-height:320px;overflow-y:auto;margin:12px 0 0;padding:10px;border-radius:6px;background:var(--panel);border:1px solid var(--line)}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:6px}th{font-weight:600;color:var(--muted);text-align:left;font-size:12px;white-space:nowrap}
th,td{padding:6px 14px 6px 0;border-top:1px solid var(--line);vertical-align:top}th:last-child,td:last-child{padding-right:0}
thead th{border-top:0}td.r,th.r{text-align:right}td.num{white-space:nowrap}td{overflow-wrap:anywhere}td.r{overflow-wrap:break-word}
table.jobs tr[data-job]{cursor:pointer}table.jobs tr[data-job]:hover{background:var(--panel-2)}table.jobs :is(th,td){padding:7px 8px}table.jobs .job{min-width:170px}
table.jobs tr.failed{box-shadow:inset 3px 0 0 var(--red)}table.jobs tr.sub .job{padding-left:24px}table.jobs .full{padding:0;border:0}table.jobs .pill{white-space:nowrap}
${Array.from({ length: 12 }, (_, i) => `table.jobs.no${i} tr>:nth-child(${i + 1}):not(.full)`)}{display:none}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr));gap:12px;margin-top:12px}
.box{border:1px solid var(--line);border-radius:10px;padding:12px;min-width:0;overflow-wrap:anywhere}.box+.box.wide{margin-top:12px}
.bh{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:4px 10px}
.set{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 12px}.set>div:first-child{flex:1 1 140px;min-width:0}.now{color:var(--blue);font-weight:600;font-size:12px}
.step{display:flex;align-items:center;gap:8px}.step button{width:34px;height:34px;padding:0;font-size:18px;line-height:1;border-radius:8px}
.step input{width:64px;background:transparent;border:1px solid var(--line);border-radius:8px;padding:6px 7px;height:34px;text-align:right;appearance:textfield}.unit{min-width:20px}
.sq{display:inline-block;width:11px;height:16px;border-radius:2px;margin-right:3px;vertical-align:middle;background:var(--faint)}.sq.succeeded{background:var(--green)}.sq:is(.failed,.lost){background:var(--red)}
.lg{display:flex;flex-wrap:wrap;gap:2px 16px;font-size:12px;color:var(--muted)}.lg i{display:inline-block;width:14px;border-top:2px solid var(--c1);vertical-align:middle;margin-right:6px}.lg i.d{border-top-style:dashed}.lg b{color:var(--text);font-variant-numeric:tabular-nums}
.plot{position:relative;border:1px solid var(--line);border-radius:8px;padding:8px 10px 5px;margin:6px 0 12px}
.gr{position:relative;margin-top:6px;height:72px;cursor:crosshair}.gr.axis{height:150px;margin:8px 0 24px 56px}.gr svg{display:block;width:100%;height:100%;overflow:visible}
.gr .cur{position:absolute;top:0;bottom:0;width:1px;background:var(--muted);pointer-events:none}
.gr .y,.gr .x{position:absolute;font-size:11px;color:var(--muted);line-height:14px;white-space:nowrap}.gr .y{right:100%;margin:-7px 7px 0 0}.gr .x{top:100%;margin-top:7px;transform:translateX(-50%)}
.ends span{white-space:nowrap}.ends span:nth-child(2){white-space:normal;text-align:center}.ends{display:flex;justify-content:space-between;gap:8px;margin-top:3px;font-size:11px;color:var(--faint)}
.tip{position:absolute;bottom:100%;margin-bottom:4px;pointer-events:none;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:5px 9px;font-size:12px;z-index:5;white-space:nowrap;box-shadow:0 1px 3px rgb(16 24 40/.2)}
.tip i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
@media(max-width:700px){.cols{grid-template-columns:1fr}th,td{padding-right:10px}.child{margin-left:12px}.jl .t{margin-left:0;flex-basis:100%}
table:is(.stack,.jobs) thead{display:none}table.stack tr{display:block;border-top:1px solid var(--line);padding:8px 0}
table.stack td{display:grid;grid-template-columns:104px minmax(0,1fr);gap:12px;border:0;padding:2px 0;text-align:left;white-space:normal}
table.stack td::before{content:attr(data-name);color:var(--muted)}
table.jobs,table.jobs :is(tbody,.full){display:block}table.jobs tr[data-job]{display:flex;flex-wrap:wrap;gap:3px 14px;border-top:1px solid var(--line);padding:9px 0}
table.jobs tr[data-job] td{border:0;padding:0;min-width:0}table.jobs tr[data-job] td:empty{display:none}table.jobs tr.failed{padding-left:9px}
table.jobs tr[data-job] .job{flex:1 1 100%;order:-1}table.jobs td:not([data-name=""])[data-name]::before{content:attr(data-name) " ";color:var(--muted)}}
`);

// --- text ------------------------------------------------------------------------------------------

class Markup { constructor(text) { this.text = text; } }
const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const shown = value => value == null || value === false ? '' : value instanceof Markup ? value.text
  : Array.isArray(value) ? value.map(shown).join('') : String(value).replace(/[&<>"']/g, sign => ESCAPES[sign]);

/** Markup from a template; every value in it is escaped unless it is markup itself. */
export const html = (parts, ...values) => new Markup(parts.reduce((text, part, i) => text + shown(values[i - 1]) + part));

const short = value => String(+value.toFixed(value < 10 ? 1 : 0));
export const amount = value => value == null ? 'not known' : String(+value.toFixed(1));
export const size = bytes => bytes == null ? 'not measured' : bytes >= 1e8 ? `${amount(bytes / 1e9)} GB` : bytes >= 1e6 ? `${short(bytes / 1e6)} MB` : `${Math.ceil(bytes / 1e3)} KB`;
export function duration(seconds) {
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${short(seconds / 60)} min`;
  return seconds < 172800 ? `${short(seconds / 3600)} h` : `${Math.round(seconds / 86400)} days`;
}
export const plural = (count, one, many = one + 's') => `${count} ${count === 1 ? one : many}`;
const midnight = seconds => new Date(seconds * 1000).setHours(0, 0, 0, 0);
export const date = seconds => new Date(seconds * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
/** A moment as a person says it at `now`: "18:15", "tomorrow 18:00", "17 Dec 04:00". */
export function moment(seconds, now) {
  const clock = new Date(seconds * 1000).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
  const days = Math.round((midnight(seconds) - midnight(now)) / 864e5);
  const day = { 0: '', 1: 'tomorrow ', '-1': 'yesterday ' }[days];
  return (day ?? `${date(seconds)} `) + clock;
}
export const typeName = type => type ? type.replace(/-/g, ' ') : 'not given';

// --- figures ---------------------------------------------------------------------------------------

/** A bar for `value` of `most`: `words` beside its name, `note` at the right, a mark at each of `marks`, in the color `level`. */
export function meter(label, words, value, most, { note = '', marks = [], level = '' } = {}) {
  const share = of => Math.max(0, Math.min(100, of / most * 100)).toFixed(1);
  return html`<div class="mtr"><div class="mh"><span class="num"><b>${label}</b> ${words}</span><span class="m num">${note}</span></div><div class="tr">${
    value != null && most ? html`<i class="${level}" style="width:${share(value)}%"></i>` : ''}${most ? marks.filter(mark => mark != null).map(mark => html`<u style="left:calc(${share(mark)}% - 1px)"></u>`) : ''}</div></div>`;
}

/** Lines over the same x places. `spots` is [{x, title, values}], x from 0 to 1; `kinds` one {name, color, most, words, dash}
 *  for each value. A null value, or more than `gap` between two spots, breaks a line. `axis` is {step, words, days}: lines
 *  across at each step, their words at the left, and [x, words] below. */
export function lines(spots, kinds, label, gap = 1, axis = null) {
  const drawn = kinds.map(({ color, most, dash }, kind) => {
    const parts = [];
    let run = [], last = null;
    const end = () => {
      if (run.length === 1) run.push(run[0]);  // no line, so it shows as a dot
      if (run.length) parts.push([run.join(' '), run[0] === run[1] && run.length === 2]);
      run = [];
    };
    for (const { x, values } of spots) {
      if (values[kind] == null || (last != null && x - last > gap)) end();
      if (values[kind] != null) { run.push(`${(x * 100).toFixed(2)},${(100 - Math.min(values[kind] / most, 1) * 100).toFixed(1)}`); last = x; }
    }
    end();
    return parts.map(([points, dot]) => html`<polyline fill="none" stroke="${color}" stroke-width="${dot ? 5 : dash ? 1.25 : 1.5}" stroke-dasharray="${dash && !dot ? '4 3' : 'none'}" stroke-linejoin="round" stroke-linecap="${dot ? 'round' : 'butt'}" vector-effect="non-scaling-stroke" points="${points}"/>`);
  });
  const most = kinds[0].most, steps = axis ? Array.from({ length: Math.round(most / axis.step) + 1 }, (_, i) => i * axis.step) : [0];
  const tips = spots.map(({ x, title, values }) => [+x.toFixed(4), title, kinds.map(({ name, color, words }, kind) => [color, `${name}: ${values[kind] == null ? 'no reading' : words(values[kind])}`])]);
  return html`<div class="gr ${axis && 'axis'}" data-points="${JSON.stringify(tips)}"><svg viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="${label}">${
    steps.map(step => html`<line x1="0" x2="100" y1="${100 - step / most * 100}" y2="${100 - step / most * 100}" stroke="var(--line)" vector-effect="non-scaling-stroke"/>`)}${drawn}</svg>${
    axis ? [steps.map(step => html`<span class="y" style="top:${100 - step / most * 100}%">${axis.words(step)}</span>`), axis.days.map(([x, day]) => html`<span class="x" style="left:${(x * 100).toFixed(1)}%">${day}</span>`)] : ''}<div class="cur" hidden></div><div class="tip" hidden></div></div>`;
}

/** A round step that cuts `most` into at most four. */
export function stepOf(most, minutes) {
  const rounds = minutes ? [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1200, 1800, 3600, 7200, 10800, 21600] : [0.1, 0.2, 0.5, 1, 2, 2.5, 5, 10, 20, 25, 50, 100];
  return rounds.find(step => most / step <= 4) ?? rounds.at(-1);
}

function hover(event) {
  const graph = event.type === 'pointerleave' ? null : event.target.closest?.('.gr');
  for (const mark of event.currentTarget.querySelectorAll('.tip, .cur')) if (mark.parentNode !== graph) mark.hidden = true;
  if (!graph || graph.dataset.points === '[]') return;
  const box = graph.getBoundingClientRect(), at = (event.clientX - box.left) / box.width, tip = graph.lastElementChild, line = tip.previousElementSibling;
  const [x, title, rows] = JSON.parse(graph.dataset.points).reduce((a, b) => Math.abs(b[0] - at) < Math.abs(a[0] - at) ? b : a);
  tip.innerHTML = shown(html`<b>${title}</b>${rows.map(([color, words]) => html`<br><i style="background:${color}"></i>${words}`)}`);
  tip.hidden = line.hidden = false;
  line.style.left = `${x * 100}%`;
  tip.style.left = `${Math.max(0, Math.min(event.clientX - box.left + 12, box.width - tip.offsetWidth))}px`;
}

// --- data ------------------------------------------------------------------------------------------

const feeds = new Map();  // address -> the one reading that all parts with that `src` share

class Feed {
  constructor(address) { this.address = address; this.parts = new Set(); this.data = null; this.error = null; this.timer = null; }

  async read() {
    clearTimeout(this.timer);
    try {
      const answer = await fetch(this.address, { cache: 'no-store' }), found = await answer.json();
      if (!answer.ok) throw new Error(found.error);
      this.data = found;
      this.error = null;
    } catch (error) {
      this.error = error instanceof TypeError ? 'the page has no answer from the executor\'s server' : error.message;
    }
    for (const part of this.parts) part.draw();
    clearTimeout(this.timer);
    if (this.parts.size && !document.hidden) this.timer = setTimeout(() => this.read(), 1000 * Math.min(...[...this.parts].map(part => part.every)));
  }
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) feeds.forEach(feed => feed.read()); });

/** Put `markup` in `box` when it changed, and keep the keyboard's place by `data-k`. */
export function paint(box, markup) {
  const text = shown(markup);
  if (box.painted === text) return;
  const key = box.getRootNode().activeElement?.dataset.k;
  box.painted = text;
  box.innerHTML = text;
  if (key) box.querySelector(`[data-k="${CSS.escape(key)}"]`)?.focus();
}

/** One part: it reads `src`, and shows `view(data)`. `act(name, element)` answers a click on a `data-act` element. */
export class Part extends HTMLElement {
  static observedAttributes = ['src'];
  every = 60;  // seconds between two readings

  connectedCallback() {
    if (!this.shadowRoot) {
      this.attachShadow({ mode: 'open' }).adoptedStyleSheets = [look];
      this.box = this.shadowRoot.appendChild(document.createElement('div'));
      this.box.addEventListener('click', event => {
        const button = event.target.closest('[data-act]');
        if (button && !event.target.closest('a')) this.act(button.dataset.act, button);
      });
      for (const kind of ['pointermove', 'pointerdown', 'pointerleave']) this.box.addEventListener(kind, hover);
    }
    this.follow();
  }

  disconnectedCallback() { this.leave(); }
  attributeChangedCallback() { if (this.shadowRoot && this.isConnected) this.follow(); }

  follow() {
    this.leave();
    const address = new URL(this.getAttribute('src') ?? '', document.baseURI).href;
    if (!feeds.has(address)) feeds.set(address, new Feed(address));
    this.feed = feeds.get(address);
    this.feed.parts.add(this);
    this.draw();
    if (this.feed.parts.size === 1) this.feed.read();
  }

  leave() {
    if (!this.feed) return;
    this.feed.parts.delete(this);
    if (!this.feed.parts.size) { clearTimeout(this.feed.timer); feeds.delete(this.feed.address); }
    this.feed = null;
  }

  draw() {
    const { data, error } = this.feed;
    if (data) this.show(data, error);
    else paint(this.box, html`<div class="s m">${error ? `Nothing to show: ${error}` : 'Reading…'}</div>`);
  }

  show(data) { paint(this.box, this.view(data)); }
  act() {}

  /** Send a change to `path`, which stands beside this part's own address. Answers the words of a refusal, or null. */
  async send(path, change = {}) {
    try {
      const answer = await fetch(new URL(path, this.feed.address), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(change) });
      if (!answer.ok) return (await answer.json()).error;
    } catch { return 'no answer from the executor\'s server'; }
    feeds.forEach(feed => feed.read());  // every part shows the change at once
    return null;
  }
}
