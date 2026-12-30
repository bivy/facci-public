// The Disk tab: what the executor's folders hold, and where jobs wrote outside their folders.
import { Part, duration, html, moment, plural, size, typeName } from './base.js';

const COUNTS = { build: count => plural(count, 'copy', 'copies'), cache: count => String(count),
  output: count => `${plural(count, 'job')}, deleted a day after unless it said otherwise`, temporary: count => `${plural(count, 'job')}, deleted when the job ends` };

class Disk extends Part {
  view({ at, free_bytes: free, held_bytes: held, totals, largest, places, unwatched_types: unwatched }) {
    const days = Math.round((at - places.since) / 86400);
    return html`<h2>Held by the executor's folders, ${size(held)}</h2><div class="s m">${free == null ? '' : `${Math.round(free / 2 ** 30)} GB of the disk is free`}</div><table>${totals.map(({ kind, title, count, bytes }) =>
      html`<tr><td>${title}</td><td class="m">${count ? COUNTS[kind]?.(count) ?? count : 'none'}</td><td class="r num">${size(bytes)}</td></tr>`)}</table>
<h3>Largest first</h3>${largest.length ? html`<table>${largest.map(folder => this.folder(folder, at))}</table>` : html`<div class="s m">The executor holds no folder.</div>`}
<h3>Written outside the declared folders, last ${days} days</h3>${places.rows.length ? html`<table><thead><tr><th>Job type</th><th>Place</th><th class="r">Jobs</th></tr></thead>${places.rows.map(({ title, place, jobs }) =>
      html`<tr><td>${title}</td><td>${place}</td><td class="r num">${jobs}</td></tr>`)}</table>` : html`<div class="s m">No job wrote outside its folders.</div>`}${
      unwatched.length ? html`<h3>Types that run without the write watcher</h3><table>${unwatched.map(({ type, reason }) => html`<tr><td>${typeName(type)}</td><td class="m">${reason}</td></tr>`)}</table>` : ''}`;
  }

  folder({ title, path, job, bytes, used_at: used, in_use: busy, unused_copy: left, delete_at: goes, can_free: free }, now) {
    const words = [busy ? 'in use' : goes != null ? `deleted ${moment(goes, now)}` : `used ${duration(Math.max(now - used, 0))} ago`, left && 'its project copy is not used'];
    return html`<tr><td title="${path}">${title}</td><td class="m">${words.filter(Boolean).join(', ')}${
      this.refused?.job === job && job != null ? html`<div class="err" role="alert">${this.refused.why}</div>` : ''}</td><td class="r num">${size(bytes)}</td><td class="r">${
      free && job != null ? html`<button data-act="free" data-job="${job}" data-k="free-${job}">Free</button>` : ''}</td></tr>`;
  }

  async act(name, button) {
    const job = +button.dataset.job, why = await this.send(`jobs/${job}/free`);
    this.refused = why && { job, why };
    if (this.isConnected) this.draw();
  }
}
customElements.define('executor-disk', Disk);
