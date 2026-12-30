// The Job types tab: how long each type runs and what it uses, by day, and the figures of each resource key.
import { Part, amount, date, duration, html, lines, plural, stepOf } from './base.js';

const MEASURES = { seconds: ['Run time', duration, 'Slowest'], memory_gb: ['Memory', value => `${amount(value)} GB`, 'Largest'], cores: ['Cores', value => `${amount(value)} ${value === 1 ? 'core' : 'cores'}`, 'Largest'] };
const noon = day => new Date(`${day}T12:00`).getTime() / 1000;
const COLOR = 'var(--c1)';

class Types extends Part {
  measure = 'seconds';

  view({ since, until, types }) {
    const span = Math.round((until - since) / 86400);
    if (!types.length) return html`<h2>Job types</h2><div class="none">No job type has a history yet. A type shows here once its jobs have run.</div>`;
    return html`<h2>Job types, last ${span} days</h2><div class="s m">The type that used the most CPU time in the last 24 hours first. A gap is a day with no run.</div><div class="act"><div class="seg">${Object.entries(MEASURES).map(([name, [title]]) =>
      html`<button data-act="${name}" data-k="${name}" aria-pressed="${name === this.measure}">${title}</button>`)}</div><div class="lg"><span><i></i>Median</span><span><i class="d"></i>${MEASURES[this.measure][2]} 10%</span></div></div>
<div style="margin-top:12px">${types.map(type => this.type(type, since, until))}</div>`;
  }

  type({ title, runs, failed, days, keys, last_day: day }, since, until) {
    const [name, words, worst] = MEASURES[this.measure], points = days[this.measure].filter(({ median }) => median != null), start = new Date(since * 1000).setHours(12, 0, 0, 0) / 1000;
    const place = at => Math.max(0, Math.min(1, (at - start) / (until - start)));
    const top = Math.max(...points.map(({ median, high }) => high ?? median)), step = stepOf(top, this.measure === 'seconds'), most = Math.ceil(top / step) * step || step;
    const spots = points.map(each => ({ x: place(noon(each.day)), title: `${date(noon(each.day))}, ${plural(each.runs, 'run')}`, values: [each.median, each.high] }));
    const under = Array.from({ length: Math.floor((until - start) / 86400) + 1 }, (_, i) => start + i * 86400).filter((_, i) => i % 3 === 0).map(at => [place(at), date(at)]);
    const pair = measure => { const [label, say, end] = MEASURES[measure], found = day[measure], words = measure === 'cores' ? amount : say; return found && `${label.toLowerCase()} ${words(found.median)}${found.high === found.median ? '' : ` (${end.toLowerCase()} 10%: ${words(found.high)})`}`; };
    return html`<div class="box wide"><div class="bh"><h3 style="margin:0">${title}</h3><span class="s m">${plural(runs, 'run')}${failed ? `, ${failed} failed` : ''}; ${plural(day.cpu_minutes, 'CPU minute')} in the last 24 hours</span></div>${points.length ? lines(spots,
      [{ name: 'Median', color: COLOR, most, words }, { name: `${worst} 10%`, color: COLOR, most, words, dash: true }], `${name} of ${title} by day`, 1.5 * 86400 / (until - start), { step, words, days: under })
      : html`<div class="none">${name} was not measured.</div>`}<div class="s m">Last 24 hours: ${day.runs ? [`${plural(day.runs, 'run')}${day.failed ? `, ${day.failed} failed` : ''}`, ...Object.keys(MEASURES).map(pair)].filter(Boolean).join('; ') : 'no run'}</div>
<table><thead><tr><th>Resource key</th><th class="r">Runs</th><th class="r">Usual time</th><th class="r">Memory</th><th class="r">Cores</th></tr></thead>${keys.map(key =>
      html`<tr><td>${key.resource_key ?? 'none'}</td><td class="r num">${key.runs}</td><td class="r num">${
        key.usual_seconds == null ? 'not known' : duration(key.usual_seconds)}</td><td class="r num">${key.memory_gb == null ? 'not known' : `${amount(key.memory_gb)} GB`}</td><td class="r num">${amount(key.cores)}</td></tr>`)}</table></div>`;
  }

  act(name) {
    this.measure = name;
    this.draw();
  }
}
customElements.define('executor-types', Types);
