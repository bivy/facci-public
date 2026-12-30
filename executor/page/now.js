// The Now tab: the executor's state, the machine's load, the three lists of jobs, and one job in full.
import { Part, amount, duration, html, lines, meter, moment, paint, plural, size, typeName } from './base.js';

class Status extends Part {
  every = 3;

  show(data, error) { this.lost = error; super.show(data); }

  view({ at, machine, version, executor, guards }) {
    const { state, since, last_pass_at: pass, paused_by: by, paused_at: paused } = executor;
    const facts = [machine, `version ${version}`, since != null && `running for ${duration(at - since)}`,
      pass == null ? 'no check yet' : `last check ${duration(Math.max(at - pass, 0))} ago`].filter(Boolean).join(', ');
    const words = { running: 'Executor is running', paused: 'New jobs are paused', stopped: 'Executor is stopped' }[state];
    return html`<div class="top"><div><div class="st" role="status"><span class="dot ${state}"></span>${words}</div><div class="s m">${facts}</div>${
      state === 'paused' ? html`<div class="s">Paused${by && ` by ${by === 'page' ? 'this page' : by}`} at ${moment(paused, at)}. Running jobs go on.</div>` : ''}${
      state === 'stopped' ? html`<div class="s">No job starts until it runs again. Jobs in the queue keep their places.${by ? ' New jobs are paused, also after a start.' : ''}</div>` : ''}${
      guards.low_disk.active ? html`<div class="s warn">Low disk: ${guards.low_disk.text}</div>` : ''}${
      guards.memory_pressure.active ? html`<div class="s warn">${guards.memory_pressure.text}</div>` : ''}${
      this.lost ? html`<div class="s warn bad">Not up to date: ${this.lost}</div>` : ''}${
      this.refused ? html`<div class="s err" role="alert">${this.refused}</div>` : ''}</div>${
      state === 'stopped' ? '' : html`<button data-act="${state === 'paused' ? 'resume' : 'pause'}" data-k="pause">${state === 'paused' ? 'Resume new jobs' : 'Pause new jobs'}</button>`}</div>`;
  }

  async act(name) {
    this.refused = await this.send('pause', { paused: name === 'pause' });
    this.draw();
  }
}

const share = (value, most) => `${Math.round(value / most * 100)}%`;
const cores = value => value == null ? 'not known' : `${amount(value)} ${value === 1 ? 'core' : 'cores'}`;
const memory = value => value == null ? 'not known' : `${amount(value)} GB`;

/** Over the state: the three meters, what is short, and the devices. Over the load: the day's graph. */
class Load extends Part {
  view(data) {
    this.every = data.points ? 60 : 3;  // the day gains a line each minute
    return data.points ? this.day(data) : this.meters(data);
  }

  meters({ load, guards, devices }) {
    if (!load) return html`<div class="strip">${['CPU', 'Memory', 'Disk'].map(name => meter(name, 'no reading'))}</div>`;
    const { cpu_cores: cpu, cpu_total: all, cpu_target_pct: target, memory_gb: used, memory_target_gb: line, memory_stop_gb: stop, disk_free_gb: free, disk_total_gb: disk } = load;
    const { hold_gb: hold, resume_gb: resume } = guards.low_disk, most = Math.max(stop * 1.08, used ?? 0), wide = Math.max(100, target) * all / 100;
    return html`<div class="strip">${
      meter('CPU', cpu == null ? 'no reading' : share(cpu, all), cpu, wide, { marks: [all * target / 100], level: cpu > all * target / 100 ? 'over' : '',
        note: `${cpu == null ? '' : `${amount(cpu)} of ${all} cores, `}target ${target}%` })}${
      meter('Memory', used == null ? 'no reading' : `${amount(used)} GB`, used, most, { marks: [line, stop], level: { 2: 'over', 4: 'red' }[load.memory_pressure] ?? '',
        note: `target ${amount(line)}, stop ${amount(stop)}${load.memory_total_gb ? `, of ${Math.round(load.memory_total_gb)} GB` : ''}` })}${
      meter('Disk', free == null ? 'no reading' : `${free < 100 ? amount(free) : Math.round(free)} GB free`, free == null ? null : disk - free, disk, {
        marks: [disk - resume, disk - hold], level: free < hold ? 'red' : free < resume ? 'over' : '', note: disk == null ? '' : `of ${Math.round(disk)} GB` })}${
      this.short(load).map(([level, words]) => html`<div class="why" role="status"><span class="pill ${level === 'problem' ? 'bad' : 'wait'}">${level === 'problem' ? 'Problem' : 'Warning'}</span> ${words}</div>`)}${
      devices.length ? html`<div class="pills" aria-label="Devices">${devices.map(this.device)}</div>` : ''}</div>`;
  }

  /** What is short now, worst words first: work that waits for a core, and memory as macOS itself says it. */
  short({ core_wait: wait, memory_pressure: level }) {
    return [wait?.level && [wait.level, `Jobs wait for a core: there is ${wait.ratio} times more work than cores, so jobs run slower. If it lasts, lower the CPU target in Settings.`],
      level === 4 ? ['problem', 'Memory is critically short: nothing starts, and the newest job of the lowest class goes back to the queue.']
        : level === 2 && ['warning', 'macOS is short of free memory, so jobs may be slow.']].filter(Boolean);
  }

  device({ title, count, held, holders }) {
    return html`<span class="pill ${held ? 'busy' : 'free'}">${title}: ${held ? `${held} of ${count} in use` : `${count} free`}${
      holders.length ? html`, <b>${holders.map(({ job, title: name }) => `${name} (job ${job})`).join(', ')}</b>` : ''}</span>`;
  }

  day({ since, until, step_seconds: step, cpu_total: all, memory_total_gb: ram, disk_total_gb: disk, points }) {
    const kinds = [
      { name: 'CPU', color: 'var(--c1)', most: 100, words: value => `${Math.round(value)}%`, of: point => point.cpu_cores == null ? null : Math.min(point.cpu_cores / all * 100, 100) },
      { name: 'Memory', color: 'var(--c2)', most: ram ?? Math.max(...points.map(point => point.memory_gb ?? 0), 1), words: value => `${value.toFixed(1)} GB`, of: point => point.memory_gb },
      { name: 'Disk free', color: 'var(--c4)', most: disk ?? Math.max(...points.map(point => point.disk_free_gb ?? 0), 1), words: value => `${Math.round(value)} GB`, of: point => point.disk_free_gb }];
    const spots = points.map(point => ({ x: Math.min((point.at - since) / (until - since), 1), title: moment(point.at, until), values: kinds.map(({ of }) => of(point)) }));
    if (!spots.some(({ values }) => values.some(value => value != null))) return html`<div class="plot s m">No load was read in the last 24 hours.</div>`;
    const last = kind => spots.map(({ values }) => values[kind]).findLast(value => value != null);
    return html`<div class="plot"><div class="lg">${kinds.map(({ name, color, words }, kind) => html`<span><i style="border-color:${color}"></i>${name} <b>${last(kind) == null ? 'no reading' : words(last(kind))}</b></span>`)}</div>${
      lines(spots, kinds, 'CPU, memory and free disk space in the last 24 hours', 2.5 * step / (until - since))}<div class="ends"><span>24 h ago</span><span>CPU to 100%, memory to ${Math.round(kinds[1].most)} GB, disk to ${Math.round(kinds[2].most)} GB</span><span>now</span></div></div>`;
  }
}

// --- jobs ------------------------------------------------------------------------------------------

const ENDS = { succeeded: 'Passed', failed: 'Failed', cancelled: 'Cancelled', lost: 'Lost' };
const LOOKS = { succeeded: 'ok', failed: 'bad', lost: 'bad' };
const WAITS = { cpu: 'CPU', memory: 'Memory', disk: 'Disk', resource: 'Device', dependency: 'Other job', sample: 'No reading', folder: 'Folder', paused: 'Paused', pending: 'Next check' };
/** The executor's reason in plain words where it is a sum of cores or memory, else as it is, without the kind that the pill says; what follows the sum stays. */
function reason({ kind, reason: text }) {
  if (!text || kind === 'pending') return 'it starts at the next check if there is room';
  const [memorySaid, used, need, line] = text.match(/^memory: ([\d.]+) GB used, needs ([\d.]+) GB, \w+ line ([\d.]+) GB/) ?? [];
  if (need) return `it needs ${amount(+need)} GB; ${amount(+used)} GB is used, and new jobs may fill ${amount(+line)} GB${text.slice(memorySaid.length)}`;
  const [cpuSaid, busy, threads, target, cpu] = text.match(/^CPU: ([\d.]+)( runnable threads)? of ([\d.]+) cores(?: busy)?, needs ([\d.]+)(?: \(.*?\))?/) ?? [];
  if (cpu) return `it needs ${cores(+cpu)}; ${threads ? `work for ${cores(+busy)} is there` : `${cores(+busy)} ${+busy === 1 ? 'is' : 'are'} busy`}, and new jobs may fill ${amount(+target)}${text.slice(cpuSaid.length)}`;
  return text.replace(/^(memory|CPU|disk|resource|device|dependency): ?/i, '');
}
const MORE = 10;  // how many rows a list shows, and adds at a press
const safe = url => /^https?:\/\//i.test(url ?? '');
const passed = (job, now) => job.started_at == null ? null : Math.max((job.finished_at ?? now) - job.started_at, 0);
const waited = job => job.started_at == null ? null : Math.max(job.started_at - job.added_at, 0);
const tag = (kind, name, text, url) => safe(url) ? html`<a class="tg ${kind}" href="${url}" target="_blank" rel="noopener" title="${name}">${text}</a> ` : html`<span class="tg ${kind}" title="${name}">${text}</span> `;
/** The project, linked by the repository label that names it, and the labels that say something more. */
function names({ project, labels }) {
  const own = labels.find(({ name, text }) => name === 'repository' && text.split('/').at(-1) === project);
  return { project: project ? tag('project', 'project', project, own?.url) : '', labels: labels.filter(label => label !== own).map(({ name, text, url }) => tag(name.replace(/[^a-z]+/g, '-'), name, text, url)) };
}
const who = ({ added_by: { agent, session } }) => [agent, session && `session "${session}"`].filter(Boolean).join(', ');
const held = devices => Object.entries(devices ?? {}).filter(([, count]) => count).map(([kind, count]) => count > 1 ? `${count} ${kind}s` : kind);
const wrote = ({ places }) => places.length ? html`<div class="s warn">Also wrote to ${places.join(', ')}</div>` : '';
/** What a job is planned at, said only where that differs from what it declared. */
const plan = ({ cores: { declared: c, planned: pc }, memory_gb: { declared: m, planned: pm } }) => pc === c && pm === m ? '' : `planned at ${cores(pc)}, ${memory(pm)} from its last runs; it declares ${cores(c)}, ${memory(m)}`;

/** [words, whether it is much slower] of a run against its usual time. */
function against(job, ran) {
  if (job.state !== 'succeeded' || !job.usual?.seconds || ran == null) return ['', false];
  const ratio = ran / job.usual.seconds;
  if (Math.abs(ratio - 1) <= 0.05) return ['as usual', false];
  return ratio >= 2 ? [`${amount(ratio)}× usual`, true] : [`${ratio > 1 ? '+' : '−'}${Math.round(Math.abs(ratio - 1) * 100)}%`, ratio > 1.5];
}

/** The jobs with each job's own jobs right after it: [{job, sub, kids}]. */
function nested(jobs) {
  const here = new Set(jobs.map(job => job.id)), kids = Map.groupBy(jobs, job => here.has(job.parent) ? job.parent : null), rows = [];
  const put = (job, sub) => { const own = kids.get(job.id) ?? []; rows.push({ job, sub, kids: own.length }); own.forEach(kid => put(kid, true)); };
  (kids.get(null) ?? []).forEach(job => put(job, false));
  return rows;
}

const lists = new Set();
let opened = null;  // the one job shown in full; it stays open when it moves to another list

class Jobs extends Part {
  every = 3;
  most = MORE;

  connectedCallback() { lists.add(this); super.connectedCallback(); }
  disconnectedCallback() { lists.delete(this); super.disconnectedCallback(); }

  /** Rows are kept, and moved only when their order changed, so an open job's log stays where it was scrolled to. */
  show(data) {
    const all = nested(data[this.list]), rows = all.slice(0, this.most), table = !!this.columns;
    const make = (name, ...inside) => { const made = document.createElement(name); made.append(...inside); return made; };
    if (!this.rows) {
      this.rows = make(table ? 'table' : 'div');
      if (table) { this.rows.className = 'jobs'; paint(this.rows.createTHead(), html`<tr>${this.columns.map(([name, right]) => html`<th class="${right && 'r'}">${name}</th>`)}</tr>`); }
      this.box.replaceChildren(this.head = make('div'), this.rows, this.foot = make('div'));
      this.box.painted = null;
    }
    paint(this.head, html`${this.top(data)}${all.length ? '' : html`<div class="none">${this.none}</div>`}${this.refused ? html`<div class="s err" role="alert">${this.refused}</div>` : ''}`);
    this.rows.hidden = !all.length;
    const old = new Map([...this.rows.children].filter(item => item.job).map(item => [item.job, item])), here = new Set(rows.map(({ job }) => job.id));
    old.forEach(item => here.has(item.job) || item.remove());  // first: a row above an open job would move it
    const before = table ? 1 : 0;  // the table's head
    rows.forEach((row, i) => {
      const { id } = row.job, item = old.get(id) ?? Object.assign(make(table ? 'tbody' : 'div', make(table ? 'tr' : 'div')), { job: id }), line = item.firstChild;
      if (this.rows.children[i + before] !== item) this.rows.insertBefore(item, this.rows.children[i + before] ?? null);
      Object.assign(line.dataset, { act: 'open', job: id });
      line.className = this.look(row);
      paint(line, this.row(row, data.at, opened === id));
      if (opened !== id) item.children[1]?.remove();
      else if (!item.children[1]) {
        const full = document.createElement('executor-job');
        full.setAttribute('src', new URL(`jobs/${id}`, this.feed.address).href);
        const cell = make('td', full);
        cell.className = 'full';
        cell.colSpan = this.columns?.length ?? 1;
        item.append(table ? make('tr', cell) : full);
      }
    });
    if (table) this.columns.forEach((_, i) => this.rows.classList.toggle(`no${i}`, rows.length > 0 && [...this.rows.tBodies].every(({ rows: [line] }) => !line.cells[i].textContent.trim())));  // a column no row fills
    paint(this.foot, all.length <= MORE ? '' : html`<div class="act">${all.length > this.most ? html`<button data-act="more" data-k="more">Show ${Math.min(MORE, all.length - this.most)} more</button>` : ''}${
      this.most > MORE ? html`<button data-act="less" data-k="less">Show ${MORE} less</button>` : ''}</div>`);
  }

  /** A job's name, which opens it, and what is said right under it. */
  name({ job, sub, kids }, open, below = '') {
    return html`${sub ? html`<span class="m">↳</span> ` : ''}<button class="name" data-k="job${job.id}" aria-expanded="${open}">${job.title}</button>${job.resource_key ? html` <span class="s m">key: ${job.resource_key}</span>` : ''}${
      kids ? html` <span class="pill" title="they stand right under it">started ${plural(kids, 'job')}</span>` : ''}${job.raised && job.state === 'queued' ? html` <span class="pill wait" title="by ${job.raised.by}">goes first</span>` : ''}${below}`;
  }

  draw() {
    if (!this.feed.data) this.rows = null;
    super.draw();
  }

  async act(name, element) {
    if (name === 'more' || name === 'less') this.most += name === 'more' ? MORE : -MORE;
    else if (name === 'open') { const job = +element.dataset.job; opened = opened === job ? null : job; }
    else this.refused = await this.send(`jobs/${element.closest('[data-job]').dataset.job}/${name}`);
    lists.forEach(list => list.feed?.data && list.draw());
  }
}

class Running extends Jobs {
  list = 'running';
  none = 'No job is running.';

  top({ running }) { return html`<h3>Running (${running.length})</h3>`; }
  look({ sub }) { return `jr${sub ? ' child' : ''}`; }

  row(row, now, open) {
    const { job } = row, ran = passed(job, now), usual = job.usual?.seconds, { project, labels } = names(job);
    const holds = [cores(job.cores.declared), memory(job.memory_gb.declared), ...held(job.devices), `class ${job.class}`].join(', ');
    return html`<div class="jl"><span>${this.name(row, open)}</span><span>${project}${labels}</span><span class="s m">${holds}</span><span class="t num">${duration(ran)}${usual ? ` of about ${duration(usual)}` : ''}</span></div><div class="tr" title="${
      usual ? '' : 'no usual time is known yet'}">${usual ? html`<i class="${ran > usual && 'over'}" style="width:${Math.min(100, ran / usual * 100).toFixed(1)}%"></i>` : ''}</div>${
      who(job) || plan(job) ? html`<div class="s m">${[who(job), plan(job)].filter(Boolean).join('; ')}</div>` : ''}${wrote(job)}`;
  }
}

class Queue extends Jobs {
  list = 'queued';
  none = 'No job waits.';
  columns = [['#'], ['Project'], ['For'], ['Job'], ['CPU', true], ['Memory', true], ['Devices'], ['Usual time', true], ['Waited', true], ['']];

  /** What the line waits for is said once, over the list; a row says only a reason of its own. */
  top({ queued }) {
    const first = queued.find(job => job.wait.place === 1);
    return html`<h2>Queue (${queued.length})</h2>${first ? html`<div class="s"><span class="pill wait" title="${first.wait.reason}">${WAITS[first.wait.kind] ?? 'Next'}</span> The line waits for <b>${first.title}</b>, the first in it: ${reason(first.wait)}</div>` : ''}`;
  }

  look({ sub }) { return sub ? 'sub' : ''; }

  row(row, now, open) {
    const { job } = row, { project, labels } = names(job), said = `declares ${cores(job.cores.declared)}, ${memory(job.memory_gb.declared)}`;
    return html`<td class="num m">${job.wait.place}</td><td>${project}</td><td>${labels}</td><td class="job">${this.name(row, open, html`<div class="s m">${
      [who(job), job.wait.place == null && `waits: ${reason(job.wait)}`].filter(Boolean).join('; ')}</div>`)}</td><td class="r num" data-name="CPU" title="${said}">${cores(job.cores.planned)}</td><td class="r num" data-name="memory" title="${said}">${
      memory(job.memory_gb.planned)}</td><td>${held(job.devices).join(', ')}</td><td class="r num" data-name="usual time">${job.usual ? duration(job.usual.seconds) : 'not known'}</td><td class="r num" data-name="waited">${
      duration(job.wait.seconds)}</td><td class="r"><button data-act="${job.raised ? 'lower' : 'raise'}" data-k="mark${job.id}">${job.raised ? 'Put back' : 'Put first'}</button></td>`;
  }
}

class Recent extends Jobs {
  list = 'recent';
  none = 'No job has finished in the last 7 days.';
  columns = [['Finished'], ['Project'], ['For'], ['Job'], ['Result'], ['Ran for', true], ['Against usual', true], ['Waited', true], ['CPU used', true], ['Peak memory', true], ['Note']];

  top({ recent }) { return html`<h2>Recently completed (${recent.length})</h2>`; }
  look({ job, sub }) { return [LOOKS[job.state] === 'bad' && 'failed', sub && 'sub'].filter(Boolean).join(' '); }

  row(row, now, open) {
    const { job } = row, { project, labels } = names(job), ran = passed(job, now), [words, slow] = against(job, ran), wait = waited(job);
    return html`<td class="num" title="${duration(now - job.finished_at)} ago">${moment(job.finished_at, now)}</td><td>${project}</td><td>${labels}</td><td class="job">${this.name(row, open, html`<div class="s m">${who(job)}</div>`)}</td><td><span class="pill ${LOOKS[job.state]}">${
      ENDS[job.state]}</span></td><td class="r num" data-name="${ran == null ? '' : 'ran for'}">${ran == null ? 'did not start' : duration(ran)}</td><td class="r num ${slow && 'amber'}">${words}</td><td class="r num" data-name="waited">${wait == null ? '' : duration(wait)}</td><td class="r num" data-name="CPU">${
      job.cores.used == null ? '' : cores(job.cores.used)}</td><td class="r num" data-name="memory">${job.memory_gb.used == null ? '' : memory(job.memory_gb.used)}</td><td class="s m">${job.detail}${wrote(job)}</td>`;
  }
}

const FOLDERS = { work: 'Works in', temporary: 'Temporary', output: 'Output', build: 'Build folder', cache: 'Cache', other: 'Other' };
const LOG_START = -65536;  // the last 64 KB first; a longer log is in its file

class Job extends Part {
  every = 3;

  show(job) {
    if (!this.main) {
      this.box.replaceChildren(this.main = document.createElement('div'));
      this.box.className = 'open';
      this.box.painted = null;
    }
    this.job = job;
    paint(this.main, this.view(job));
  }

  disconnectedCallback() { this.closeLog(); super.disconnectedCallback(); }

  draw() {
    if (!this.feed.data) this.main = null;  // its row was moved, so it reads again
    super.draw();
  }

  view(job) {
    const now = job.at ?? Date.now() / 1000, ran = passed(job, now), wait = waited(job);
    const usual = job.usual ? `${duration(job.usual.seconds)}, from ${job.usual.from === 'type' ? 'this type\'s' : 'the'} last ${job.usual.runs === 1 ? 'run' : `${job.usual.runs} runs`}` : 'not known yet';
    const pairs = [['Added by', who(job) || 'not given'], ['Added at', moment(job.added_at, now)], wait != null && ['Waited', duration(wait)], job.wait && ['Waits for', job.wait.reason ?? reason(job.wait)], job.parent && ['Started by', `job ${job.parent}`],
      ['Type', typeName(job.type)], ['Class', job.class], ['Resource key', job.resource_key ?? 'none'], ['Usual time', usual],
      ['Passed time', ran == null ? 'not started' : duration(ran)], job.attempt > 1 && ['Attempt', job.attempt], job.exit_code != null && ['Exit code', job.exit_code], held(job.devices).length && ['Devices', held(job.devices).join(', ')],
      job.detail && ['Why it ended', job.detail], ['Command', job.command.join(' ')]].filter(Boolean);
    return html`<div class="cols"><div><div class="lab">Job ${job.id}</div><div class="kv">${pairs.map(([name, text]) => html`<span class="m">${name}</span><span>${text}</span>`)}</div></div>
<div><div class="lab">Declared and used</div><div style="display:grid;gap:6px">${this.use('Cores', job.cores, '', job)}${this.use('Memory', job.memory_gb, ' GB', job)}</div>
<div class="lab next">Folders</div><div class="kv">${job.folders.length ? job.folders.map(folder => this.folder(folder, job, now)) : html`<span class="m">None yet</span><span></span>`}${
  job.places.length ? html`<span class="warn">Also wrote to</span><span>${job.places.join(', ')}</span>` : ''}${
  job.watched && job.watched !== 'watched' ? html`<span class="m">Writes elsewhere</span><span>${job.watched}</span>` : ''}</div>${job.events.length ? html`<div class="lab next">What happened, newest first</div><div class="kv">${job.events.toReversed().map(({ at, kind, detail }) => html`<span class="m num">${moment(at, now)}</span><span>${
  kind.replace(/-/g, ' ').replace(/^./, first => first.toUpperCase())}${detail ? `: ${detail}` : ''}</span>`)}</div>` : ''}</div></div><div class="act">${
  job.can.cancel ? html`<button data-act="cancel" data-k="cancel">Cancel job</button>` : ''}${job.can.raise ? html`<button data-act="raise" data-k="mark">Put first</button>` : ''}${job.can.lower ? html`<button data-act="lower" data-k="mark">Put back</button>` : ''}${job.can.free ? html`<button data-act="free" data-k="free">Free its output</button>` : ''}<button data-act="log" data-k="log" aria-expanded="${!!this.log}">${this.log ? 'Close log' : 'Open log'}</button>${
  this.refused ? html`<span class="s err" role="alert">${this.refused}</span>` : ''}</div>`;
  }

  use(name, { declared, planned, used }, unit, job) {
    if (used != null) return meter(name, `${amount(used)} used of ${amount(declared)}${unit} declared`, used, Math.max(declared, used) * 1.25, { marks: [declared], level: used > declared ? 'over' : '' });
    const plan = planned == null || planned === declared ? '' : `, planned at ${amount(planned)}${unit}`;
    return html`<div class="s">${name}: declared ${amount(declared)}${unit}${plan}, ${job.started_at == null ? 'not started' : job.finished_at == null ? 'use is known when it ends' : 'use not measured'}</div>`;
  }

  folder({ kind, name, path, shared, bytes, delete_at: goes, freed_at: freed }, job, now) {
    const inside = kind !== 'work' && job.project_root && path.startsWith(`${job.project_root}/`);
    const words = kind === 'work' ? [path] : [name, freed == null ? size(bytes) : `deleted ${moment(freed, now)}`, inside && 'in the project',
      kind === 'build' && 'for this project copy', shared && 'shared', freed == null && goes != null && `deleted ${moment(goes, now)}`];
    return html`<span class="m">${FOLDERS[kind] ?? kind}</span><span title="${path}">${words.filter(Boolean).join(', ')}</span>`;
  }

  async act(name) {
    if (name === 'log') this.log ? this.closeLog() : this.openLog();
    else this.refused = await this.send(`${this.job.id}/${name}`);
    if (this.isConnected) this.draw();
  }

  openLog() {
    this.log = this.box.appendChild(document.createElement('pre'));
    this.log.tabIndex = 0;
    this.log.textContent = 'Reading…';
    this.readLog(this.log, LOG_START);
  }

  closeLog() {
    this.log?.remove();
    this.log = null;
  }

  async readLog(log, from) {
    let wait = 2000;
    try {
      const answer = await fetch(new URL(`${this.job.id}/log?from=${from}`, this.feed.address), { cache: 'no-store' }), found = await answer.json();
      if (!answer.ok) throw new Error(found.error);
      if (this.log !== log) return;
      const below = log.scrollHeight - log.scrollTop - log.clientHeight < 30;
      if (from === LOG_START) log.textContent = '';
      log.append(found.text);
      if (below || from === LOG_START) log.scrollTop = log.scrollHeight;
      if (found.ended) { if (!log.textContent) log.textContent = 'The log is empty.'; return; }
      if (found.text) wait = 500;
      else if (!log.textContent) { log.textContent = 'Nothing in the log yet.'; found.next = LOG_START; }
      from = found.next;
    } catch (error) {
      if (this.log === log && from === LOG_START) log.textContent = `The log cannot be read: ${error.message}`;
    }
    setTimeout(() => this.log === log && this.readLog(log, from), wait);
  }
}

for (const [name, part] of Object.entries({ status: Status, load: Load, running: Running, queue: Queue, recent: Recent, job: Job })) customElements.define(`executor-${name}`, part);
