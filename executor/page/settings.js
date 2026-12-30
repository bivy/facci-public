// The Settings tab: capacity, the guards, what admission plans, and the schedule.
import { Part, amount, duration, html } from './base.js';

const unit = (value, name) => name === '%' ? `${Math.round(value)}%` : `${amount(value)} ${name}`;

class Capacity extends Part {
  connectedCallback() {
    const first = !this.shadowRoot;
    super.connectedCallback();
    if (!first) return;
    this.box.addEventListener('input', () => { this.typing = true; });  // a new reading never takes away what is being typed
    this.box.addEventListener('focusout', () => { this.typing = false; });
    this.box.addEventListener('change', event => this.change(event.target));
  }

  show(data) { if (!this.typing) super.show(data); }

  view({ capacity, devices }) {
    const box = ({ title, name, value, low, high, unit: of = '' }, words, now, group) => html`<div class="box set"><div><b>${title}</b><div class="s m">${words}</div>${now ? html`<div class="now">Now: ${now}</div>` : ''}${
      this.said?.name === name ? html`<div class="s ${this.said.why ? 'err' : 'm'}" role="status">${this.said.why ?? 'Saved'}</div>` : ''}</div><div class="step"><button data-act="step" data-by="-1" data-k="${name}-" aria-label="Lower ${title}">−</button><input type="number" step="any" min="${low}" max="${high}" value="${value}" aria-label="${title}" data-group="${group}" data-name="${name}" data-k="${name}"><span class="s m unit">${of}</span><button data-act="step" data-by="1" data-k="${name}+" aria-label="Raise ${title}">+</button></div></div>`;
    return html`<h2>Capacity</h2><div class="s m">What new jobs start by. A change counts from the next start; a running job is never stopped.</div><div class="cards">${
      capacity.map(each => box(each, `${each.note}; ${amount(each.low)} to ${amount(each.high)}`, each.now == null ? 'no reading' : unit(each.now, each.unit), 'capacity'))}${
      devices.map(each => box({ ...each, name: each.kind, value: each.count }, `${each.low} to ${each.high}`, `${each.running} in use`, 'devices'))}</div>`;
  }

  /** One step of a −/+ button, saved like a typed figure. */
  act(name, button) {
    const field = button.parentNode.querySelector('input'), step = field.dataset.name.endsWith('_pct') ? 5 : field.dataset.group === 'devices' ? 1 : 0.5;
    field.value = Math.max(+field.min, Math.min(+field.max, +field.value + step * button.dataset.by));
    this.change(field);
  }

  async change({ value, dataset: { group, name } }) {
    const number = value === '' ? null : +value;
    const why = await this.send('settings', { [group]: { [name]: group === 'devices' ? { count: number } : number } });
    if (!why) await this.feed?.read();  // the figure drawn is the saved one, which the next press steps from
    this.typing = false;
    this.said = { name, why };
    if (why) this.box.painted = null;  // the saved figure comes back
    if (this.feed) this.draw();
  }
}

class Guards extends Part {
  view({ guards: { low_disk: disk, memory_pressure: memory } }) {
    const box = (title, words, { active, text }) => html`<div class="box"><div class="bh"><b>${title}</b><span class="pill ${active ? 'bad' : active == null ? '' : 'ok'}">${active ? 'Holds new jobs' : active == null ? 'Not known' : 'Clear'}</span></div><div class="s m">${words}</div>${
      text === 'Clear' ? '' : html`<div class="s">${text}</div>`}</div>`;
    return html`<h2>Guards</h2><div class="s m">What holds new jobs back whatever the settings say.</div><div class="cards">${
      box('Low disk', `New jobs wait under ${disk.hold_gb} GB free, until ${disk.resume_gb} GB${disk.free_gb == null ? '' : `; ${amount(disk.free_gb)} GB is free`}`, disk)}${
      box('Memory pressure', `New jobs wait when macOS says memory is critically short${memory.level == null ? '' : `; it says ${{ 1: 'normal', 2: 'warning', 4: 'critical' }[memory.level]}`}`, memory)}</div>`;
  }
}

class Admission extends Part {
  view({ admission: { classes, days } }) {
    const need = ({ cores, memory_gb: memory }) => `${amount(cores)} ${cores === 1 ? 'core' : 'cores'}, ${amount(memory)} GB`;
    return html`<h2>Admission</h2><div class="s m">What each kind of job is planned at: what its last runs used, or what it declares until enough runs are known.</div>${classes.length ? html`<table class="stack"><thead><tr><th>Type and key</th><th>Project</th><th class="r">Declared</th><th class="r">Planned at</th><th class="r">Runs</th></tr></thead>${classes.map(each =>
      html`<tr><td data-name="Type and key">${each.title}${each.resource_key && `, ${each.resource_key}`}</td><td class="m" data-name="Project">${each.project ?? 'none'}</td><td class="r num" data-name="Declared">${need(each.declared)}</td><td class="r num" data-name="Planned at">${need(each.planned)}</td><td class="r num" data-name="Runs">${each.runs}</td></tr>`)}</table>` : html`<div class="s m">No job of a known type has run in the last 14 days.</div>`}
<h3>Admission by day</h3>${days.length ? html`<table><thead><tr><th>Day</th><th class="r">Jobs</th><th class="r">A job ran for</th><th class="r">Jobs waited</th></tr></thead>${[...days].reverse().map(day =>
      html`<tr><td>${new Date(`${day.day}T12:00`).toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })}</td><td class="r num">${day.jobs}</td><td class="r num">${duration(day.busy_seconds)}</td><td class="r num">${duration(day.wait_seconds)}</td></tr>`)}</table>` : html`<div class="s m">No job has started in the last 7 days.</div>`}`;
  }
}

const ENDS = { succeeded: 'passed', failed: 'failed', cancelled: 'cancelled', lost: 'lost' };

class Schedule extends Part {
  view({ at: now, schedule }) {
    if (!schedule.length) return html`<h2>Schedule</h2><div class="none">Nothing is scheduled.</div>`;
    return html`<h2>Schedule</h2><div class="s m">Each runs as a job when the Mac has room, or at its latest start. The squares are its last runs, the newest at the right: green passed, red failed, grey cancelled.</div><table class="stack"><thead><tr><th>Job</th><th>Added by</th><th>When</th><th>Needs</th><th>Last runs</th><th>Last run</th><th>Next</th></tr></thead>${schedule.map(each => {
      const counts = Object.entries(ENDS).map(([state, word]) => [each.last_runs.filter(run => run === state).length, word]).filter(([count]) => count), { last } = each;
      const ended = last && [ENDS[last.state].replace(/^./, first => first.toUpperCase()), last.seconds != null && `ran ${duration(last.seconds)}`, last.finished_at != null && `${duration(Math.max(now - last.finished_at, 0))} ago`, last.text].filter(Boolean).join(', ');
      return html`<tr><td data-name="Job"><b>${each.title}</b></td><td data-name="Added by">${each.added_by}</td><td data-name="When">${
        each.daily.length ? `every day ${each.daily.join(' and ')}` : `every ${duration(each.every_seconds)}`}</td><td class="num" data-name="Needs">${each.cores == null ? 'none declared' : `${amount(each.cores)} ${each.cores === 1 ? 'core' : 'cores'}, ${amount(each.memory_gb)} GB`}</td><td data-name="Last runs"><span title="${
        counts.map(pair => pair.join(' ')).join(', ')}">${each.last_runs.length ? each.last_runs.toReversed().map(state => html`<i class="sq ${state}"></i>`) : 'none yet'}</span></td><td data-name="Last run"><span class="${
        ['failed', 'lost'].includes(last?.state) ? 'warn bad' : ''}">${ended || 'none yet'}</span></td><td data-name="Next">${
        each.held ? `held: ${each.held}` : each.next_at == null ? 'now' : each.next_at > now ? `in ${duration(each.next_at - now)}` : 'due'}</td></tr>`;
    })}</table>`;
  }
}

for (const [name, part] of Object.entries({ capacity: Capacity, guards: Guards, admission: Admission, schedule: Schedule })) customElements.define(`executor-${name}`, part);
