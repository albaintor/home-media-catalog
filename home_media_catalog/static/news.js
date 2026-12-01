// News tab, ported from iOS: physical-media and streaming editorial feeds
// aggregated by the server (browsers cannot read cross-origin RSS), with
// source and tag filters, three display modes and local read tracking.
import { tr, displayLocale } from './i18n.js';

const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const root = new URL('.', window.location.href);
const PREFERENCES = 'news_preferences_v1';
const SEEN = 'news_seen_v1:';
const MODES = ['grid', 'list', 'detailed'];
const MODE_LABELS = {grid: '▦ Grille', list: '☷ Liste', detailed: '▤ Détaillé'};
const SCOPES = {physical: 'Sorties physiques & actualités', streaming: 'Actualités streaming'};
const GROUP_LABELS = {kind: 'Type de média', genre: 'Genres & thèmes', topic: 'Sujets éditoriaux', format: 'Formats physiques'};
const UNKNOWN = {kind: 'unknownKind', genre: 'unknownGenre', topic: 'unknownTopic', format: 'unknownFormat'};
const TAG_LABELS = {
  movie: 'Films', series: 'Séries', unknownKind: 'Type non précisé',
  action: 'Action', adventure: 'Aventure', animation: 'Animation', comedy: 'Comédie', crime: 'Policier',
  documentary: 'Documentaire', drama: 'Drame', family: 'Famille', fantasy: 'Fantastique', history: 'Histoire',
  horror: 'Horreur', music: 'Musique', mystery: 'Mystère', romance: 'Romance', scienceFiction: 'Science-fiction',
  thriller: 'Thriller', war: 'Guerre', western: 'Western', kdrama: 'K-drama', cdrama: 'C-drama', jdrama: 'J-drama',
  unknownGenre: 'Genre non précisé',
  release: 'Annonces de sortie', newSeason: 'Nouvelles saisons', renewal: 'Renouvellements', cancellation: 'Annulations',
  trailer: 'Bandes-annonces', casting: 'Casting', production: 'Production et tournage', review: 'Critiques et recommandations',
  ratings: 'Audiences et classements', interview: 'Interviews', industry: 'Industrie', awards: 'Récompenses',
  reality: 'Téléréalité', celebrity: 'People', kpop: 'K-pop et musique', physicalEdition: 'Éditions physiques',
  preorder: 'Précommandes', collector: 'Éditions collector', steelbook: 'Steelbooks', restoration: 'Restaurations',
  deals: 'Bons plans', hardware: 'Matériel home cinéma', arrival: 'Arrivées en streaming', departure: 'Départs du streaming',
  unknownTopic: 'Autres sujets', uhd: '4K Ultra HD Blu-ray', bluray: 'Blu-ray', bluray3d: 'Blu-ray 3D', dvd: 'DVD',
  unknownFormat: 'Format non précisé'
};

function readJSON(key, fallback) {
  try { const value = JSON.parse(localStorage.getItem(key)); return value ?? fallback; } catch { return fallback; }
}
function writeJSON(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage is optional */ }
}
function defaultRegion() {
  try {
    const region = new Intl.Locale(navigator.language || 'fr-FR').maximize().region || '';
    return /^[A-Z]{2}$/.test(region) ? region : 'FR';
  } catch { return 'FR'; }
}
const saved = readJSON(PREFERENCES, {});
const strings = value => Array.isArray(value) ? value.filter(item => typeof item === 'string').slice(0, 200) : [];
const prefs = {
  scope: saved.scope === 'streaming' ? 'streaming' : 'physical',
  mode: MODES.includes(saved.mode) ? saved.mode : 'grid',
  region: /^[A-Z]{2}$/.test(saved.region || '') ? saved.region : defaultRegion(),
  disabledSources: {physical: strings(saved.disabledSources?.physical), streaming: strings(saved.disabledSources?.streaming)},
  disabledTags: strings(saved.disabledTags),
  selectedTags: strings(saved.selectedTags)
};
const state = {snapshots: {}, loading: {}, query: '', started: false};
function persist() { writeJSON(PREFERENCES, prefs); }

async function api(path) {
  const response = await fetch(new URL('api/v1/' + path, root), {credentials: 'same-origin', cache: 'no-store'});
  if (!response.ok) {
    let message = 'HTTP ' + response.status;
    try { const data = await response.json(); if (typeof data.detail === 'string') message = data.detail; } catch { /* not JSON */ }
    throw new Error(message);
  }
  return response.json();
}

function seenSet(scope) { return new Set(strings(readJSON(SEEN + scope, null))); }
function saveSeen(scope, seen, current) {
  // Keep identities still published plus a bounded recent history.
  const ids = [...seen];
  const live = new Set(current.map(item => item.id));
  writeJSON(SEEN + scope, [...ids.filter(id => live.has(id)), ...ids.filter(id => !live.has(id))].slice(0, 2000));
}
function tagsIn(item, group, groups) {
  const tags = (item.tags || []).filter(tag => (groups[group] || []).includes(tag));
  return tags.length ? tags : [UNKNOWN[group]];
}
// Same semantics as iOS MediaNewsTagFilter: hidden tags exclude a group
// when nothing else remains (topics exclude explicitly); display choices
// keep only matching items; physical formats apply to the physical scope.
function matchesTags(item, scope, groups) {
  const disabled = new Set(prefs.disabledTags), selected = new Set(prefs.selectedTags);
  if (!disabled.size && !selected.size) return true;
  for (const group of Object.keys(groups)) {
    const choices = group === 'topic' ? [] : (groups[group] || []).filter(tag => selected.has(tag) && !disabled.has(tag));
    if (group === 'format' && scope !== 'physical') { if (choices.length) return false; continue; }
    const tags = tagsIn(item, group, groups);
    const enabled = tags.filter(tag => !disabled.has(tag));
    if (!enabled.length) return false;
    if (group === 'topic' && tags.some(tag => disabled.has(tag))) return false;
    if (choices.length && !enabled.some(tag => choices.includes(tag))) return false;
  }
  return true;
}
function matchesQuery(item) {
  const query = state.query.trim().normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
  if (!query) return true;
  const haystack = [item.title, item.excerpt, item.source, ...(item.publisher_tags || []),
    ...(item.tags || []).map(tag => tr(TAG_LABELS[tag] || tag))].join(' ')
    .normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
  return query.split(/\s+/).every(word => haystack.includes(word));
}
function visibleItems(snapshot) {
  const disabled = new Set(prefs.disabledSources[snapshot.scope]);
  return (snapshot.items || []).filter(item => !disabled.has(item.source) &&
    matchesTags(item, snapshot.scope, snapshot.tag_groups || {}) && matchesQuery(item));
}
function relativeDate(value) {
  if (!value) return '';
  const time = Date.parse(value.length === 10 ? value + 'T12:00:00Z' : value);
  if (!Number.isFinite(time)) return '';
  if (value.length === 10) return new Date(time).toLocaleDateString(displayLocale(), {day: 'numeric', month: 'short', year: 'numeric'});
  const minutes = Math.round((Date.now() - time) / 60000);
  const format = new Intl.RelativeTimeFormat(displayLocale(), {numeric: 'auto'});
  if (Math.abs(minutes) < 60) return format.format(-minutes, 'minute');
  if (Math.abs(minutes) < 1440) return format.format(-Math.round(minutes / 60), 'hour');
  if (Math.abs(minutes) < 10080) return format.format(-Math.round(minutes / 1440), 'day');
  return new Date(time).toLocaleDateString(displayLocale(), {day: 'numeric', month: 'short', year: 'numeric'});
}
function safeURL(value) {
  try { const parsed = new URL(value); return parsed.protocol === 'https:' ? parsed.href : null; } catch { return null; }
}
function sourceIcon(item) {
  if (item.source === 'TMDB') return '<img class="news-source-icon" src="static/tmdb-logo.svg" alt="">';
  const page = safeURL(item.url);
  return page ? `<img class="news-source-icon" src="${esc(new URL('/favicon.ico', page).href)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : '';
}
function tagChips(item, groups) {
  return (item.tags || []).filter(tag => TAG_LABELS[tag] && !String(tag).startsWith('unknown'))
    .slice(0, 6).map(tag => `<span class="news-tag news-tag-${esc(Object.keys(groups).find(group => (groups[group] || []).includes(tag)) || 'topic')}">${esc(TAG_LABELS[tag])}</span>`).join('');
}
function card(item, seen, groups, featured = false) {
  const image = safeURL(item.image) || safeURL(item.poster);
  const unread = !seen.has(item.id);
  return `<button type="button" class="news-card${featured ? ' featured' : ''}${unread ? ' unread' : ''}" data-news-item="${esc(item.id)}">` +
    `<span class="news-card-image">${image ? `<img src="${esc(image)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : '<span class="news-card-placeholder" aria-hidden="true">✦</span>'}</span>` +
    `<span class="news-card-body"><span class="news-card-meta">${unread ? '<span class="news-unread-dot" aria-label="Non lu"></span>' : ''}${sourceIcon(item)}<span>${esc(item.source)}</span><span aria-hidden="true">·</span><time datetime="${esc(item.date || '')}">${esc(relativeDate(item.date))}</time></span>` +
    `<strong class="news-card-title" data-i18n-ignore>${esc(item.title)}</strong>` +
    (item.detail ? `<small class="news-card-detail">${esc(item.detail)}</small>` : '') +
    `<span class="news-card-excerpt" data-i18n-ignore>${esc(item.excerpt || '')}</span>` +
    `<span class="news-card-tags">${tagChips(item, groups)}</span></span></button>`;
}
function releaseCard(item, seen) {
  const poster = safeURL(item.poster);
  return `<button type="button" class="news-release${seen.has(item.id) ? '' : ' unread'}" data-news-item="${esc(item.id)}">` +
    `<span class="news-release-poster">${poster ? `<img src="${esc(poster)}" alt="" loading="lazy">` : '<span aria-hidden="true">◎</span>'}</span>` +
    `<strong data-i18n-ignore>${esc(item.title)}</strong><small>${esc(relativeDate(item.date))}</small></button>`;
}

function renderOptions(snapshot) {
  const groups = snapshot.tag_groups || {};
  const disabledSources = new Set(prefs.disabledSources[snapshot.scope]);
  const disabledTags = new Set(prefs.disabledTags), selectedTags = new Set(prefs.selectedTags);
  const sources = (snapshot.sources || []).map(source => `<button type="button" class="news-chip" data-news-source="${esc(source.name)}" aria-pressed="${!disabledSources.has(source.name)}">${disabledSources.has(source.name) ? '○' : '✓'} ${esc(source.name)} <small>${Number(source.count) || 0}</small></button>`).join('');
  const groupChips = (group, attribute, active) => (groups[group] || []).filter(tag => TAG_LABELS[tag]).map(tag =>
    `<button type="button" class="news-chip" data-${attribute}="${esc(tag)}" aria-pressed="${active.has(tag)}">${esc(TAG_LABELS[tag])}</button>`).join('');
  const displayGroups = ['kind', 'genre', ...(snapshot.scope === 'physical' ? ['format'] : [])];
  $('news-options-content').innerHTML =
    `<section><h3>Sources</h3><div class="news-chips">${sources}</div></section>` +
    `<section><h3>Afficher uniquement</h3>${displayGroups.map(group => `<p class="news-group-label">${esc(GROUP_LABELS[group])}</p><div class="news-chips">${groupChips(group, 'news-select', selectedTags)}</div>`).join('')}</section>` +
    `<section><h3>Masquer les sujets</h3><p class="hint">Les articles portant uniquement des sujets masqués disparaissent du fil.</p>${Object.keys(groups).filter(group => group !== 'format' || snapshot.scope === 'physical').map(group => `<p class="news-group-label">${esc(GROUP_LABELS[group])}</p><div class="news-chips">${groupChips(group, 'news-hide', disabledTags)}</div>`).join('')}</section>` +
    `<button type="button" class="text-button" id="news-reset-filters">Réinitialiser les filtres</button>`;
  const active = disabledSources.size + disabledTags.size + selectedTags.size;
  $('news-options-count').textContent = active ? String(active) : '';
}

function render() {
  const snapshot = state.snapshots[prefs.scope];
  for (const button of document.querySelectorAll('[data-news-scope]'))
    button.setAttribute('aria-pressed', String(button.dataset.newsScope === prefs.scope));
  $('news-region-label').hidden = prefs.scope !== 'physical';
  $('news-mode').textContent = MODE_LABELS[prefs.mode];
  $('news-mode').dataset.mode = prefs.mode;
  if (!snapshot) return;
  renderOptions(snapshot);
  const groups = snapshot.tag_groups || {};
  const seen = seenSet(snapshot.scope);
  const items = visibleItems(snapshot);
  const releases = items.filter(item => item.category === 'physical')
    .sort((a, b) => String(a.date).localeCompare(String(b.date)));
  const articles = items.filter(item => item.category !== 'physical');
  const featured = state.query ? [] : articles.filter(item => safeURL(item.image)).slice(0, 5);
  const featuredIDs = new Set(featured.map(item => item.id));
  const unread = items.filter(item => !seen.has(item.id)).length;
  $('news-summary').textContent = [
    `${items.length.toLocaleString(displayLocale())} ${tr(items.length > 1 ? 'articles' : 'article')}`,
    unread ? `${unread.toLocaleString(displayLocale())} ${tr(unread > 1 ? 'non lus' : 'non lu')}` : '',
    snapshot.updated_at ? `${tr('Mis à jour')} ${relativeDate(snapshot.updated_at)}` : ''
  ].filter(Boolean).join(' · ');
  $('news-mark-read').disabled = !unread;
  const warnings = snapshot.warnings || [];
  $('news-warning').hidden = !warnings.length;
  $('news-warning').textContent = warnings.join(' — ');
  const results = $('news-results');
  results.className = 'news-results news-mode-' + prefs.mode;
  results.innerHTML =
    (featured.length ? `<section class="news-featured" aria-label="À la une"><h3>À la une</h3><div class="news-featured-row">${featured.map(item => card(item, seen, groups, true)).join('')}</div></section>` : '') +
    (releases.length ? `<section class="news-releases" aria-label="Sorties physiques"><h3>Sorties physiques (TMDB, ${esc(snapshot.region)})</h3><div class="news-release-row">${releases.map(item => releaseCard(item, seen)).join('')}</div></section>` : '') +
    `<section class="news-feed" aria-label="Fil d’actualités"><h3>Dernières actualités</h3><div class="news-grid">${articles.filter(item => !featuredIDs.has(item.id)).map(item => card(item, seen, groups)).join('') || '<p class="empty-state">Aucun article ne correspond aux filtres.</p>'}</div></section>`;
  updateBadge();
}
function updateBadge() {
  let total = 0;
  for (const scope of Object.keys(SCOPES)) {
    const snapshot = state.snapshots[scope];
    if (!snapshot) continue;
    const seen = seenSet(scope);
    const disabled = new Set(prefs.disabledSources[scope]);
    total += (snapshot.items || []).filter(item => !disabled.has(item.source) && !seen.has(item.id) &&
      matchesTags(item, scope, snapshot.tag_groups || {})).length;
  }
  const badge = $('news-badge');
  badge.hidden = !total;
  badge.textContent = total > 99 ? '99+' : String(total);
}

async function load(scope = prefs.scope, {refresh = false, silent = false, force = false} = {}) {
  if (state.loading[scope] && !refresh && !force) return state.loading[scope];
  const language = displayLocale().slice(0, 2).toLowerCase() === 'fr' ? 'fr' : 'en';
  const params = new URLSearchParams({scope, region: prefs.region, language});
  if (refresh) params.set('refresh', 'true');
  if (!silent) {
    $('news-refresh').disabled = true;
    $('news-status').textContent = tr('Chargement des actualités…');
  }
  const task = (async () => {
    try {
      const snapshot = await api('news?' + params);
      // A region change superseded this request; its own request renders.
      if (state.loading[scope] !== task) return;
      // Like iOS, the very first snapshot is a read baseline: only later
      // articles are reported as unread.
      if (readJSON(SEEN + scope, null) === null) saveSeen(scope, new Set(snapshot.items.map(item => item.id)), snapshot.items);
      state.snapshots[scope] = snapshot;
      if (!silent) $('news-status').textContent = '';
      if (scope === prefs.scope && !$('news-page').hidden) render();
      else updateBadge();
    } catch (error) {
      if (!silent) $('news-status').textContent = tr('Actualités indisponibles : ') + error.message;
    } finally {
      if (state.loading[scope] === task) {
        delete state.loading[scope];
        if (!silent) $('news-refresh').disabled = false;
      }
    }
  })();
  state.loading[scope] = task;
  return task;
}
// Unread badge on the News link, computed in the background like iOS.
let badgeTimer = null;
function scheduleBadge() {
  clearTimeout(badgeTimer);
  badgeTimer = setTimeout(() => {
    for (const scope of Object.keys(SCOPES)) if (!state.snapshots[scope]) void load(scope, {silent: true});
  }, 4000);
}

function openArticle(id) {
  const snapshot = state.snapshots[prefs.scope];
  const item = snapshot?.items.find(entry => entry.id === id);
  if (!item) return;
  const seen = seenSet(snapshot.scope);
  seen.add(item.id);
  saveSeen(snapshot.scope, seen, snapshot.items);
  const image = safeURL(item.image) || safeURL(item.poster);
  const link = safeURL(item.url);
  const paragraphs = (item.body && item.body.length ? item.body : [item.excerpt]).filter(Boolean);
  $('news-article-content').innerHTML =
    (image ? `<div class="news-article-image"><img src="${esc(image)}" alt="" referrerpolicy="no-referrer" onerror="this.parentElement.remove()"></div>` : '') +
    `<p class="news-card-meta">${sourceIcon(item)}<span>${esc(item.source)}</span><span aria-hidden="true">·</span><time>${esc(relativeDate(item.date))}</time></p>` +
    `<h2 id="news-article-title" data-i18n-ignore>${esc(item.title)}</h2>` +
    (item.detail ? `<p class="muted">${esc(item.detail)}</p>` : '') +
    `<div class="news-card-tags">${tagChips(item, snapshot.tag_groups || {})}</div>` +
    `<div class="news-article-body" data-i18n-ignore>${paragraphs.map(text => `<p>${esc(text)}</p>`).join('')}</div>` +
    (item.publisher_tags?.length ? `<p class="hint" data-i18n-ignore>${item.publisher_tags.map(esc).join(' · ')}</p>` : '') +
    (link ? `<a class="primary news-article-link" href="${esc(link)}" target="_blank" rel="noopener noreferrer">${item.source === 'TMDB' ? 'Voir sur TMDB' : 'Lire l’article original'} ↗</a>` : '');
  if (!$('news-article-dialog').open) $('news-article-dialog').showModal();
  render();
}

function route() {
  const active = window.location.hash === '#news';
  $('news-page').hidden = !active;
  $('news-link').setAttribute('aria-current', active ? 'page' : 'false');
  if (active && !$('app').hidden) {
    if (state.snapshots[prefs.scope]) render(); else void load();
  }
}

export function startNews() {
  if (state.started || !$('news-page')) return;
  state.started = true;
  $('news-region').value = prefs.region;
  if ($('news-region').value !== prefs.region) {
    $('news-region').insertAdjacentHTML('beforeend', `<option value="${esc(prefs.region)}">${esc(prefs.region)}</option>`);
    $('news-region').value = prefs.region;
  }
  $('news-page').addEventListener('click', event => {
    const scope = event.target.closest('[data-news-scope]');
    if (scope) {
      prefs.scope = scope.dataset.newsScope; persist();
      render();
      if (!state.snapshots[prefs.scope]) void load(prefs.scope);
      return;
    }
    const item = event.target.closest('[data-news-item]');
    if (item) { openArticle(item.dataset.newsItem); return; }
    const source = event.target.closest('[data-news-source]');
    const select = event.target.closest('[data-news-select]');
    const hide = event.target.closest('[data-news-hide]');
    if (source) {
      const list = new Set(prefs.disabledSources[prefs.scope]);
      if (list.has(source.dataset.newsSource)) list.delete(source.dataset.newsSource); else list.add(source.dataset.newsSource);
      prefs.disabledSources[prefs.scope] = [...list];
    } else if (select || hide) {
      const key = select ? 'selectedTags' : 'disabledTags', tag = (select || hide).dataset[select ? 'newsSelect' : 'newsHide'];
      const list = new Set(prefs[key]);
      if (list.has(tag)) list.delete(tag); else list.add(tag);
      prefs[key] = [...list];
    } else if (event.target.closest('#news-reset-filters')) {
      prefs.disabledSources[prefs.scope] = []; prefs.disabledTags = []; prefs.selectedTags = [];
    } else return;
    persist();
    render();
  });
  $('news-refresh').addEventListener('click', () => void load(prefs.scope, {refresh: true}));
  $('news-mode').addEventListener('click', () => {
    prefs.mode = MODES[(MODES.indexOf(prefs.mode) + 1) % MODES.length]; persist(); render();
  });
  $('news-region').addEventListener('change', () => {
    prefs.region = $('news-region').value; persist();
    delete state.snapshots.physical;
    void load('physical', {force: true, silent: prefs.scope !== 'physical'});
  });
  $('news-search').addEventListener('input', () => { state.query = $('news-search').value; render(); });
  $('news-mark-read').addEventListener('click', () => {
    const snapshot = state.snapshots[prefs.scope];
    if (!snapshot) return;
    const seen = seenSet(snapshot.scope);
    for (const item of snapshot.items) seen.add(item.id);
    saveSeen(snapshot.scope, seen, snapshot.items);
    render();
  });
  window.addEventListener('hashchange', route);
  window.addEventListener('media-app-ready', () => { route(); scheduleBadge(); });
  route();
}
