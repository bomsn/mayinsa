/* Render stored content as text, never HTML. Memory is untrusted user/agent input. */
const $ = id => document.getElementById(id);
const PAGE_SIZE = 12;
const APP_NAME = document.body?.dataset.app || '';
const state = {csrf: '', projects: [], types: [], project: '', view: 'active', offset: 0,
  total: 0, items: [], selected: null, listRequest: 0, readerRequest: 0, taxonomyRequest: 0,
  editId: null, editorOriginal: '', contentLimit: 2000, saving: false, unauthorized: false,
  editorTaxonomyRequest: 0, organizeKind: 'project', organizing: false, kind: '', status: '',
  sort: 'updated', facets: {},
  rawList: null, queryKey: '', mutation: null, connectionsRequest: 0, bootstrapRequest: 0,
  proposalsRequest: 0, proposalsProject: '', proposalsSince: '7d', proposalsQueryKey: '',
  proposalsCount: {total: 0, recent: 0}, proposalsData: null,
  boardRequest: 0, boardProject: '', boardStage: '', boardQueryKey: '', boardData: null,
  boardCount: {active: 0, stale: 0, blocked: 0}, handoffsProjectKey: '', handoffsData: null, handoffsCount: {unread: 0},
  agentsRequest: 0, agentNicheRequest: 0, agentsMeta: {endpoint: '', base_url: '', app: APP_NAME},
  createdAgentKey: null, snippetTab: 'claude-code', creatingAgentKey: false,
  usage: {projects: 0, projects_limit: 25, memories: 0, memories_limit: 10000, agent_keys: 0, agent_keys_limit: 25},
  deletingAccount: false};
const cache = {lists: new Map(), memories: new Map(), taxonomy: new Map(), history: new Map(),
  connections: null, proposals: new Map(), agents: null};
const revoking = new Set();
const revokingKeys = new Set();
const actingProposals = new Map();
const actingBoard = new Set();
const actingHandoffs = new Set();
const BOARD_STAGES = new Set(['open', 'in_progress', 'blocked', 'done', 'dropped']);
let listController, readerController, proposalsController, boardController, agentsController;
const ICONS_HREF = document.querySelector('use[href*="/assets/icons.svg"]')?.getAttribute('href')?.split('#')[0] || '/assets/icons.svg';
function enter(node) {
  node.classList.remove('content-enter');
  void node.offsetWidth;
  node.classList.add('content-enter');
}
function putCache(map, key, value) {
  map.delete(key); map.set(key, value);
  if (map.size > 60) map.delete(map.keys().next().value);
}
function listParams() {
  const params = new URLSearchParams({state: state.view === 'archived' ? 'archived' : 'active',
    offset: state.offset, limit: PAGE_SIZE, query: $('search').value.trim()});
  if (state.project) params.set('project', state.project);
  if ($('type-filter').value) params.set('type', $('type-filter').value);
  if ($('niche-filter').value) params.set('niche', $('niche-filter').value);
  if (state.kind) params.set('kind', state.kind);
  if (state.status) params.set('status', state.status);
  if (state.sort !== 'updated') params.set('sort', state.sort);
  return params;
}
function matchesStatus(memory) {
  if (!state.status) return true;
  return state.status === 'unfinished' ? UNFINISHED.includes(memory.status) : memory.status === state.status;
}
function matches(memory, ignoreKind = false) {
  const params = listParams();
  const query = params.get('query').toLowerCase();
  return inactive(memory) === (state.view === 'archived') &&
    (!state.project || memory.project === state.project) &&
    (!params.get('type') || memory.type === params.get('type')) &&
    (!params.get('niche') || memory.niche === params.get('niche')) &&
    (ignoreKind || ((!state.kind || memory.kind === state.kind) && matchesStatus(memory))) &&
    (!query || [memory.content, memory.subject, JSON.stringify(memory.metadata)].join(' ').toLowerCase().includes(query));
}
/* Overlay pending writes on fresh responses too: a delayed read must not undo immediate feedback. */
function withMutation(result) {
  const mutation = state.mutation;
  if (!mutation) return result;
  const {original} = mutation, after = mutation.kind === 'archive' ? null : mutation.optimistic;
  // A pending write moves each count by what it adds that this list shows, minus what it
  // takes away that it showed: marking an item done leaves "Still to do" at once.
  const counted = (row, ignoreKind = false) => row && matches(row, ignoreKind) ? 1 : 0;
  let items = result.items.filter(row => row.id !== original?.id);
  if (counted(after) && (state.offset === 0 || result.items.some(row => row.id === original?.id))) items.unshift(after);
  if (mutation.kind === 'archive' && state.view === 'archived') items = result.items;
  const facets = {...result.facets};
  for (const [row, sign] of [[original, -1], [after, 1]]) {
    if (counted(row, true)) facets[row.kind] = Math.max(0, Number(facets[row.kind] || 0) + sign);
  }
  return {...result, items: items.slice(0, PAGE_SIZE), facets,
    total: Math.max(0, Number(result.total) - counted(original) + counted(after))};
}
// A list row has no body, links or version count. A version never changes, so what the
// reader loaded for it still holds: a list refresh must not blank the open reader.
const DETAIL_KEYS = ['body', 'links', 'versions'];
function withDetail(row) {
  const known = cache.memories.get(row.id);
  return known?.body === undefined ? row : {...row, ...Object.fromEntries(DETAIL_KEYS.map(key => [key, known[key]]))};
}
function sameMemory(left, right) {
  return left && ['content', 'metadata', 'subject', 'source', 'tier', 'expired_at',
    'superseded_by_id', 'type_title', 'project_title', 'niche_title', 'surfacing_policy',
    'item_no', 'status', 'origin', 'client', 'agent', 'kind', 'body', 'body_chars', 'fields', 'roi', 'links']
    .every(key => JSON.stringify(left[key]) === JSON.stringify(right[key])) &&
    new Date(left.updated_at).getTime() === new Date(right.updated_at).getTime();
}
function paintList(result, animate = false) {
  state.rawList = result;
  const visible = withMutation(result);
  state.items = visible.items; state.total = Number(visible.total); state.facets = visible.facets || {};
  const listed = state.items.find(row => row.id === state.selected?.id);
  const selected = listed && withDetail(listed);
  if (selected && !selected.pending && !state.selected.pending) {
    const unchanged = sameMemory(state.selected, selected);
    state.selected = selected;
    if (!unchanged) {
      const historySelected = $('reader').querySelector('[role=tab][aria-selected=true]')?.textContent === 'Version history';
      const scroll = $('reader').querySelector('.reader-body')?.scrollTop || 0;
      renderReader(selected);
      if (historySelected) {cache.history.delete(selected.id); $('reader').querySelectorAll('[role=tab]')[1].click();}
      else $('reader').querySelector('.reader-body').scrollTop = scroll;
    }
  }
  renderCollections(); renderList();
  $('result-count').textContent = state.total.toLocaleString();
  $('result-context').textContent = state.total === 1 ? ' memory' : ' memories';
  $('page-range').textContent = state.total ? `${state.offset + 1}-${state.offset + state.items.length} of ${state.total.toLocaleString()}` : 'No memories to display';
  $('previous').disabled = state.offset === 0; $('next').disabled = state.offset + PAGE_SIZE >= state.total;
  $('previous').title = state.offset === 0 ? 'You are on the first page' : 'Previous page of memories';
  $('next').title = state.offset + PAGE_SIZE >= state.total ? 'You are on the last page' : 'Next page of memories';
  $('previous').setAttribute('aria-label', 'Previous page of memories'); $('next').setAttribute('aria-label', 'Next page of memories');
  if (animate) enter($('memory-list'));
}
function skeletonList() {
  state.items = []; state.rawList = null; state.total = 0; state.facets = {};
  renderCollections(); $('memory-list').replaceChildren();
  for (let i = 0; i < 6; i++) {
    const row = el('div', 'skeleton-card'); row.setAttribute('aria-hidden', 'true');
    const copy = el('div', 'skeleton-copy');
    for (const width of ['short', 'long', 'medium']) copy.append(el('div', 'skeleton-line ' + width));
    row.append(el('div', 'skeleton-icon'), copy); $('memory-list').append(row);
  }
  $('result-count').textContent = 'Loading'; $('result-context').textContent = ' memories';
  $('page-range').textContent = 'Loading page…'; $('previous').disabled = state.offset === 0; $('next').disabled = true;
}
function stopLibraryRequests() {
  listController?.abort(); readerController?.abort(); state.listRequest++; state.readerRequest++;
  $('memory-list').setAttribute('aria-busy', 'false'); $('reader').setAttribute('aria-busy', 'false');
}
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  svg.classList.add('icon'); svg.setAttribute('aria-hidden', 'true');
  use.setAttribute('href', ICONS_HREF + '#' + name); svg.append(use);
  return svg;
}
let noticeTimer;
function showNotice(message, error = false, actions = []) {
  clearTimeout(noticeTimer);
  $('notice').replaceChildren(document.createTextNode(message));
  for (const [text, run] of actions) {
    const button = el('button', 'text-button', text); button.onclick = () => {$('notice').hidden = true; run();}; $('notice').append(' ', button);
  }
  // An error or an offer to act stays until dismissed: it must not vanish while being read.
  const lasting = error || actions.length > 0;
  if (lasting) {
    const dismiss = el('button', 'icon-button notice-dismiss'); dismiss.append(icon('close'));
    dismiss.setAttribute('aria-label', 'Dismiss'); dismiss.onclick = () => {$('notice').hidden = true;};
    $('notice').append(dismiss);
  }
  $('notice').className = 'notice' + (error ? ' error' : '') + (lasting ? ' actionable' : '');
  $('notice').hidden = false;
  if (!lasting) noticeTimer = setTimeout(() => {$('notice').hidden = true;}, 5000);
}
// Server notes are written for agents, in fragments; shown to a person they read as a sentence.
const sentence = text => text ? text.charAt(0).toUpperCase() + text.slice(1) + (/[.!?]$/.test(text) ? '' : '.') : '';
async function api(path, options = {}) {
  const response = await fetch('/app/api/' + path, {
    credentials: 'same-origin', ...options,
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': state.csrf, ...options.headers}
  });
  if (response.status === 401) {
    state.unauthorized = true;
    clearCreatedAgentKey();
    showNotice('Your session ended. Sign in in another tab, then return here to continue.', true);
    const link = el('a', '', 'Sign in'); link.href = '/login'; link.target = '_blank'; link.rel = 'noopener';
    const dismiss = $('notice').querySelector('.notice-dismiss');
    if (dismiss) dismiss.before(' ', link); else $('notice').append(' ', link);
    throw Object.assign(new Error('Your session ended. Sign in in another tab, then retry. Your draft is still here.'), {status: 401});
  }
  let body;
  try { body = await response.json(); } catch { throw new Error('The server could not complete this request. Please try again.'); }
  if (!response.ok) throw Object.assign(new Error(typeof body.detail === 'string' ? body.detail : 'Please check the form and try again.'), {status: response.status});
  return body;
}
const date = value => value ? new Intl.DateTimeFormat(undefined, {month: 'short', day: 'numeric', year: 'numeric'}).format(new Date(value)) : 'Unknown date';
const fullDate = value => value ? new Date(value).toLocaleString() : 'Not recorded';
const label = value => String(value || '').replaceAll('-', ' ').replaceAll('_', ' ').replaceAll('/', ' / ').replace(/\b\w/g, character => character.toUpperCase());
// A period after one of these, or after a lone letter (an initial, "U.S."), ends no sentence.
const ABBREVIATIONS = new Set(['e.g', 'i.e', 'etc', 'vs', 'cf', 'approx', 'incl', 'esp', 'al',
  'mr', 'mrs', 'ms', 'dr', 'jr', 'sr', 'fig', 'inc', 'ltd', 'corp']);
function firstSentence(content) {
  // The first non-empty line, up to the first . ! or ? that ends a sentence.
  const line = String(content || '').split('\n').find(part => part.trim()) || '';
  const ends = /[.!?](?=\s)/g;
  for (let match; (match = ends.exec(line));) {
    if (line[match.index] === '.') {
      const word = line.slice(0, match.index).split(/\s/).pop().replace(/^[("'[]+/, '').toLowerCase();
      if (ABBREVIATIONS.has(word) || /^(?:[a-z]\.)*[a-z]$/.test(word)) continue;
    }
    return line.slice(0, match.index + 1);
  }
  return line;
}
const title = memory => {
  const explicit = memory.metadata?.title;
  // A rule's key (metadata.topic, the subject) is a machine key like "reddit post day",
  // not a heading: untitled entries are headed by their first sentence.
  const text = String(explicit || firstSentence(memory.content).trim() || label(memory.subject) || 'Untitled memory')
    .replace(/^\s*(?:#{1,6}\s+|[-*]\s+|\d+\.\s+)/, '').trim();
  return text.length > 80 ? text.slice(0, 77).replace(/\s+\S*$/, '').trimEnd() + '…' : text;
};
function preview(memory) {
  // The card's second line continues after its heading: the whole entry under an explicit
  // title, else what follows the first sentence (never the heading again, even when a long
  // first sentence was cut short).
  const content = memory.content;
  if (memory.metadata?.title) return content;
  const first = firstSentence(content);
  return content.slice(content.indexOf(first) + first.length).replace(/^[\s.!?]+/, '').trim();
}
const inactive = memory => Boolean(memory.expired_at || memory.tier === 'archive');
// Item numbers, lifecycle and provenance, as agents name them (#n) and as the user set
// them. Shown as text; class names come only from these fixed lists.
const STATUS = {proposed: 'Proposed', active: 'Active', retired: 'Retired', open: 'Open',
  parked: 'Parked', done: 'Done', dropped: 'Dropped'};
// origin is what the writer declared: 'user' means the user directed it (an agent saving
// what the user said), not that the user typed it here; only user_verified is checked.
// What a save from here records: the user's own entry, through the dashboard.
const SAVED_HERE = {origin: 'user', client: 'dashboard', source: 'dashboard', agent: null};
const ORIGIN = {user: 'User-directed', user_verified: 'Confirmed by you', agent: 'Inferred by an agent',
  import: 'Imported', system: 'Added by the system'};
function provenanceText(memory) {
  const who = memory.origin === 'agent' && memory.agent
    ? 'Inferred by ' + memory.agent
    : [ORIGIN[memory.origin], memory.agent && '(' + memory.agent + ')'].filter(Boolean).join(' ');
  return [who, memory.client && 'via ' + memory.client].filter(Boolean).join(' ');
}
function itemTags(memory) {
  const tags = [];
  if (Number.isInteger(memory.item_no)) tags.push(el('span', 'item-ref', '#' + memory.item_no));
  // a merged item has no status of its own any more (it lives on in the item it went
  // into), so its last one would read as still in force
  if (STATUS[memory.status] && !memory.links?.merged_into && memory.merged_into_item == null) tags.push(el('span', 'status-chip status-' + memory.status, STATUS[memory.status]));
  return tags;
}
// What a type holds decides how agents see it: rules are always in context, the backlog
// is listed and ranked, records show as recent entries, notes surface when relevant.
const KINDS = ['rule', 'item', 'record', 'note', 'pointer'];
const KIND_TAB = {rule: 'Rules', item: 'Backlog', record: 'Records', note: 'Notes', pointer: 'Pointers'};
const KIND_ONE = {rule: 'Rule in force', item: 'Backlog item', record: 'Record', note: 'Note', pointer: 'Pointer'};
const KIND_ICON = {rule: 'pin', item: 'check', record: 'history', note: 'file', pointer: 'book'};
const ITEM_STATUSES = ['open', 'active', 'parked', 'done', 'dropped'];
const UNFINISHED = ['open', 'active', 'parked'];
const STATUS_FILTERS = {
  item: [['unfinished', 'Still to do'], ['open', 'Open'], ['active', 'Active'], ['parked', 'Parked'], ['done', 'Done'], ['dropped', 'Dropped'], ['', 'Any status']],
  rule: [['', 'Any status'], ['active', 'In force'], ['proposed', 'Proposed'], ['retired', 'Retired']]};
const SCORES = [['impact', 'Impact'], ['effort', 'Effort'], ['confidence', 'Confidence']];
const LINK_NAME = {merged_from: 'Merged into this', possible_dup: 'May say the same as', relates: 'Related to',
  supersedes: 'Replaces', superseded_by: 'Replaced by', merged_into: 'Merged into'};
const kindOf = memory => KINDS.includes(memory.kind) ? memory.kind : 'note';
const inForce = memory => !inactive(memory) && (memory.kind !== 'rule' || memory.status === 'active');
const typeName = memory => memory.type_title !== memory.type ? memory.type_title : label(memory.type);
function roiOf(fields) {
  const {impact, effort, confidence} = fields || {};
  return [impact, effort, confidence].every(Number.isInteger) && effort > 0 ? Math.round(impact * confidence / effort * 100) / 100 : null;
}
function renderCollections() {
  $('collection-tabs').replaceChildren();
  // A kind the project has a type for keeps its tab while empty: an empty backlog is news, not absence.
  const held = new Set(state.types.map(type => type.kind));
  const kinds = KINDS.filter(kind => Number(state.facets[kind] || 0) > 0 || state.kind === kind || held.has(kind));
  const rows = [['', 'All memories', 'library'], ...kinds.map(kind => [kind, KIND_TAB[kind], KIND_ICON[kind]])];
  $('collection-tabs').hidden = false;
  const total = Object.values(state.facets).reduce((sum, count) => sum + Number(count), 0);
  for (const [kind, name, symbol] of rows) {
    const button = el('button', 'collection-tab' + (state.kind === kind ? ' selected' : ''));
    // the open tab counts what its list shows (after the status filter); the others, their kind
    const count = !state.rawList ? '…' : state.kind === kind ? state.total : kind ? state.facets[kind] || 0 : total;
    button.append(icon(symbol), el('span', '', name), el('span', 'collection-count', count));
    button.setAttribute('aria-pressed', String(state.kind === kind));
    button.onclick = () => chooseKind(kind);
    $('collection-tabs').append(button);
  }
}
function chooseKind(kind) {
  // The backlog opens on what is still to do, as an agent's list does; finished work is a
  // filter away. The archive holds versions and archived entries, so it shows them all.
  state.kind = kind; state.status = kind === 'item' && state.view === 'active' ? 'unfinished' : '';
  if (state.sort === 'roi' && kind !== 'item') state.sort = 'updated';
  state.offset = 0; clearReader(); renderListControls(); loadMemories();
}
function renderListControls() {
  const options = STATUS_FILTERS[state.kind];
  $('status-filter').hidden = !options;
  $('status-filter').replaceChildren(...(options || []).map(([value, text]) => new Option(text, value)));
  if (options) $('status-filter').value = state.status;
  const sorts = [['updated', 'Recently updated'], ['newest', 'Newest first'], ...(state.kind === 'item' ? [['roi', 'Best ROI first']] : [])];
  $('sort-order').replaceChildren(...sorts.map(([value, text]) => new Option(text, value)));
  $('sort-order').value = state.sort;
}
function setOptions(select, rows, first) {
  select.replaceChildren(new Option(first, ''));
  for (const row of rows) select.add(new Option(row.title || label(row.slug), row.slug));
}
function renderProjects() {
  const focused = document.activeElement?.dataset.project;
  $('projects').replaceChildren();
  for (const project of state.projects) {
    const button = el('button', 'project-item' + (state.project === project.slug ? ' selected' : ''));
    button.dataset.project = project.slug;
    button.setAttribute('aria-pressed', String(state.project === project.slug));
    const monogram = el('span', 'project-monogram', (project.title || project.slug).slice(0, 1).toUpperCase()); monogram.setAttribute('aria-hidden', 'true');
    button.append(monogram,
      el('span', 'project-name', project.title || label(project.slug)));
    button.title = project.description || project.title || project.slug;
    button.onclick = () => chooseProject(project.slug);
    $('projects').append(button);
    if (focused === project.slug) button.focus({preventScroll: true});
  }
  if (!state.projects.length) $('projects').append(el('p', 'subtle', 'No projects yet.'));
  const delta = state.mutation?.kind === 'create' ? 1 : state.mutation?.kind === 'archive' ? -1 : 0;
  $('active-count').textContent = Math.max(0, state.projects.reduce((sum, p) => sum + Number(p.memories), 0) + delta);
}
function renderProposalsIndicators() {
  const total = Number(state.proposalsCount?.total || 0);
  const recent = Number(state.proposalsCount?.recent || 0);
  $('proposals-count').textContent = total > 0 ? String(total) : '';
  $('proposals-count').classList.toggle('has-proposals', total > 0);
  const showBanner = state.view === 'active' && !state.project && total > 0;
  $('proposals-banner').hidden = !showBanner;
  if (showBanner) {
    const noun = n => n === 1 ? 'proposed rule' : 'proposed rules';
    let copy;
    if (recent > 0 && recent < total) copy = `${recent} ${noun(recent)} in the last 7 days (${total} total waiting). Nothing blocks on review.`;
    else if (recent > 0) copy = `${recent} ${noun(recent)} in the last 7 days waiting for review. Nothing blocks on review.`;
    else copy = `${total} older ${noun(total)} waiting for review. Nothing blocks on review.`;
    $('proposals-banner-text').textContent = copy;
  }
}
function renderBoardIndicator() {
  const active = Number(state.boardCount?.active || 0);
  const stale = Number(state.boardCount?.stale || 0);
  const unread = Number(state.handoffsCount?.unread || 0);
  const total = active + unread;
  const badge = $('board-count');
  if (!badge) return;
  badge.textContent = total > 0 ? String(total) : '';
  badge.classList.toggle('has-proposals', total > 0 && stale === 0);
  badge.classList.toggle('has-stale', stale > 0);
  const bits = [];
  if (active > 0) bits.push(`${active} active`);
  if (stale > 0) bits.push(`${stale} stale lease(s)`);
  if (unread > 0) bits.push(`${unread} unread handoff note(s)`);
  badge.title = bits.join(', ');
}
function renderHeading() {
  const project = state.projects.find(p => p.slug === state.project);
  const archived = state.view === 'archived';
  const connections = state.view === 'connections';
  const proposalsView = state.view === 'proposals';
  const boardView = state.view === 'board';
  const agentsView = state.view === 'agents';
  $('page-title').textContent = proposalsView ? 'Proposals' : boardView ? 'Board' : agentsView ? 'Agents' : connections ? 'Connections' : archived ? 'Archive' : project ? project.title || label(project.slug) : 'All memories';
  document.querySelector('.heading-icon').replaceChildren(icon(proposalsView ? 'inbox' : boardView ? 'board' : agentsView ? 'key' : connections ? 'connections' : archived ? 'archive' : 'library'));
  $('page-context').textContent = proposalsView ? 'Weekly review' : boardView ? 'Shared coordination whiteboard' : agentsView ? 'Hosted agent fleet' : connections ? 'Your memory, wherever you work' : archived ? 'Your archive and previous versions' : project ? 'Project memory' : 'Your personal knowledge library';
  $('page-description').textContent = proposalsView ? 'Proposed rules wait here until you put them in force or decline them. Nothing blocks on review.' : boardView ? 'Active leases, blocked items, and recent trails across your agents. Release stuck claims or mark work done.' : agentsView ? 'Create a key for each hosted agent. Its handle and defaults come from the key, never from tool arguments.' : connections ? 'Manage the agents you have connected to your workspace.' : archived ? 'A record of what changed, and what you moved aside.' : project?.description || 'Everything worth keeping, ready when you need it.';
  $('breadcrumb').textContent = proposalsView ? 'Proposals' : boardView ? 'Board' : agentsView ? 'Agents' : connections ? 'Connections' : project ? project.title || label(project.slug) : archived ? 'Archive & history' : 'All memories';
  for (const view of ['active', 'proposals', 'board', 'archived', 'agents', 'connections']) {
    $('nav-' + view).classList.toggle('selected', state.view === view);
    $('nav-' + view).setAttribute('aria-pressed', String(state.view === view));
  }
  $('new-memory').hidden = proposalsView || boardView || agentsView || connections || archived;
  $('new-agent-key').hidden = !agentsView;
  $('library').hidden = proposalsView || boardView || agentsView || connections;
  $('proposals').hidden = !proposalsView;
  $('board').hidden = !boardView;
  $('agents').hidden = !agentsView;
  $('connections').hidden = !connections;
  renderProposalsIndicators();
  renderBoardIndicator();
  renderProjects();
  renderOnboarding();
}
async function fetchTaxonomyMap(projects, force = false) {
  if (!projects.length) return [];
  const need = force ? projects : projects.filter(slug => !cache.taxonomy.has(slug));
  if (need.length) {
    if (!force && need.length === 1) {
      const slug = need[0];
      const data = await api('taxonomy/' + encodeURIComponent(slug));
      putCache(cache.taxonomy, slug, data);
    } else if (force && projects.length === 1) {
      const slug = projects[0];
      const data = await api('taxonomy/' + encodeURIComponent(slug));
      putCache(cache.taxonomy, slug, data);
    } else {
      const res = await api('taxonomy');
      for (const [slug, data] of Object.entries(res.projects || {})) {
        putCache(cache.taxonomy, slug, data);
      }
    }
  }
  return projects.map(slug => cache.taxonomy.get(slug) || {types: [], niches: []});
}
function applyFilterTaxonomy(taxonomies) {
  const unique = key => [...new Map(taxonomies.flatMap(data => data[key]).map(row => [row.slug, row])).values()]
    .sort((a, b) => (a.title || label(a.slug)).localeCompare(b.title || label(b.slug)));
  const data = {types: unique('types'), niches: unique('niches')};
  state.types = data.types;
  const oldType = $('type-filter').value, oldNiche = $('niche-filter').value;
  setOptions($('type-filter'), data.types, 'All types'); setOptions($('niche-filter'), data.niches, 'All categories');
  $('type-filter').value = oldType; $('niche-filter').value = oldNiche;
  $('type-filter').disabled = false; $('niche-filter').disabled = false;
  renderCollections();
}
async function chooseProject(project) {
  stopProposalsRequest(); stopBoardRequest(); stopAgentsRequest();
  clearCreatedAgentKey();
  state.project = project; state.offset = 0; state.kind = ''; state.status = ''; state.sort = 'updated';
  renderListControls();
  if (state.view === 'connections' || state.view === 'proposals' || state.view === 'board' || state.view === 'agents') state.view = 'active';
  $('type-filter').value = ''; $('niche-filter').value = '';
  clearReader(); renderHeading();
  const version = ++state.taxonomyRequest;
  const projects = project ? [project] : state.projects.map(row => row.slug);
  if (projects.every(slug => cache.taxonomy.has(slug))) applyFilterTaxonomy(projects.map(slug => cache.taxonomy.get(slug)));
  else {
    setOptions($('type-filter'), [], 'Loading types…'); setOptions($('niche-filter'), [], 'Loading categories…');
    $('type-filter').disabled = true; $('niche-filter').disabled = true;
  }
  const list = loadMemories();
  try {
    const taxonomies = await fetchTaxonomyMap(projects, false);
    if (version !== state.taxonomyRequest) return;
    applyFilterTaxonomy(taxonomies);
  } catch (error) {
    if (version === state.taxonomyRequest) {
      setOptions($('type-filter'), [], 'All types'); setOptions($('niche-filter'), [], 'All categories');
      $('type-filter').disabled = false; $('niche-filter').disabled = false;
      if (error.status !== 401) showNotice(error.message, true);
    }
  }
  await list;
}
function clearReader() {
  readerController?.abort(); state.selected = null; state.readerRequest++;
  $('reader').setAttribute('aria-busy', 'false');
  const wrap = el('div', 'reader-empty');
  const symbol = el('span', 'reader-symbol'); symbol.append(icon('book'));
  wrap.append(symbol, el('h2', '', 'A little room to focus.'),
    el('p', '', 'Select a memory to read it, explore its history, or make a change.'));
  $('reader').replaceChildren(wrap);
}
function emptyList(message, description, retry = false) {
  $('memory-list').setAttribute('aria-busy', 'false');
  const wrap = el('div', 'empty-state');
  wrap.append(el('h2', '', message), el('p', '', description));
  if (retry) {
    const button = el('button', 'secondary', 'Try again');
    button.onclick = typeof retry === 'function' ? retry : () => loadMemories();
    wrap.append(button);
  }
  $('memory-list').replaceChildren(wrap);
}
async function loadMemories(selectId) {
  const version = ++state.listRequest;
  listController?.abort(); const controller = listController = new AbortController();
  const params = listParams(), key = params.toString();
  const changed = key !== state.queryKey; state.queryKey = key;
  const cached = cache.lists.get(key);
  if (cached) paintList(cached, changed);
  else if (changed || !state.rawList) skeletonList();
  $('memory-list').setAttribute('aria-busy', 'true');
  try {
    const result = await api('memories?' + params, {signal: controller.signal});
    if (version !== state.listRequest) return;
    if (result.total > 0 && state.offset >= result.total) {
      state.offset = Math.floor((result.total - 1) / PAGE_SIZE) * PAGE_SIZE;
      return loadMemories(selectId);
    }
    putCache(cache.lists, key, result);
    for (const memory of result.items) putCache(cache.memories, memory.id, withDetail(memory));
    paintList(result, !cached && changed);
    if (selectId) await openMemory(selectId);
    else if (state.selected && !state.selected.pending && !state.items.some(m => m.id === state.selected.id)) clearReader();
  } catch (error) {
    if (version !== state.listRequest || error.name === 'AbortError') return;
    if (state.rawList) {if (error.status !== 401) showNotice('Showing the last loaded memories. Refresh failed: ' + error.message, true);}
    else {$('result-count').textContent = 'Unavailable'; $('page-range').textContent = 'Couldn’t load page'; emptyList('Couldn’t load your memories.', error.message, true);}
  } finally { if (version === state.listRequest) $('memory-list').setAttribute('aria-busy', 'false'); }
}
function renderList() {
  const focused = document.activeElement?.dataset.memory;
  $('memory-list').replaceChildren();
  if (!state.items.length) {
    const filtered = $('search').value || $('type-filter').value || $('niche-filter').value || (state.status && state.status !== 'unfinished');
    if (!filtered && state.kind === 'item' && state.view !== 'archived') emptyList('Nothing left to do here.', 'Ideas, plans and tasks that you or your agents save appear here, with their status and ROI.');
    else emptyList(filtered ? 'No matches this time.' : state.view === 'archived' ? 'A clean slate.' : 'A little space for something good.',
      filtered ? 'Try a different search or clear your filters.' : state.view === 'archived' ? 'Archived memories and previous versions will appear here.' : 'Add your first memory, or let a connected agent save one.');
    return;
  }
  for (const memory of state.items) {
    const button = el('button', 'memory-card' + (state.selected?.id === memory.id ? ' selected' : '') + (memory.pending ? ' pending' : ''));
    button.dataset.memory = memory.id;
    button.setAttribute('aria-pressed', String(state.selected?.id === memory.id));
    const visual = el('span', 'memory-icon kind-' + kindOf(memory) + (inForce(memory) ? '' : ' not-in-force')); visual.append(icon(KIND_ICON[kindOf(memory)]));
    const top = el('div', 'card-top');
    const tags = el('span', 'card-tags');
    tags.append(el('span', 'badge' + (inactive(memory) ? ' archived' : ''), typeName(memory)), ...itemTags(memory));
    if (memory.agent) tags.append(el('span', 'agent-chip', memory.agent));
    if (memory.roi !== null && memory.roi !== undefined) tags.append(el('span', 'roi-chip', 'ROI ' + Number(memory.roi)));
    top.append(tags, el('time', 'card-date', date(memory.updated_at)));
    const bottom = el('div', 'card-bottom');
    const arrow = el('span', 'card-arrow'); arrow.append(icon('arrow-up-right'));
    bottom.append(el('span', '', memory.project_title), el('span', '', memory.niche ? '/ ' + (memory.niche_title || label(memory.niche)) : '/ Project-wide'), arrow);
    const text = el('div', 'card-copy');
    text.append(top, el('h3', '', String(title(memory)).slice(0, 180)));
    const excerpt = preview(memory);
    if (excerpt && String(title(memory)) !== excerpt) text.append(el('p', 'preview', excerpt));
    if (!state.project) text.append(bottom);
    button.append(visual, text); button.onclick = () => openMemory(memory.id);
    $('memory-list').append(button);
    if (focused === memory.id) button.focus({preventScroll: true});
  }
}
async function openMemory(id) {
  const version = ++state.readerRequest;
  readerController?.abort(); const controller = readerController = new AbortController();
  const pending = state.mutation?.optimistic;
  const cached = pending && (id === pending.id || id === state.mutation.original?.id) ? pending : cache.memories.get(id) || state.items.find(memory => memory.id === id);
  state.selected = cached || {id}; renderList();
  if (cached) {renderReader(cached); enter($('reader'));}
  else {const skeleton = el('div', 'reader-skeleton'); for (const width of ['short', 'long', 'medium', 'long', 'long']) skeleton.append(el('div', 'skeleton-line ' + width)); $('reader').replaceChildren(skeleton);}
  if (window.innerWidth <= 900) $('reader').scrollIntoView({block: 'start', behavior: 'instant'});
  if (cached?.pending) {$('reader').setAttribute('aria-busy', 'false'); return;}
  $('reader').setAttribute('aria-busy', 'true');
  try {
    const memory = await api('memories/' + encodeURIComponent(id), {signal: controller.signal});
    if (version !== state.readerRequest) return;
    putCache(cache.memories, memory.id, memory);
    const unchanged = sameMemory(cached, memory);
    state.selected = memory; renderList(); if (!unchanged) renderReader(memory);
  } catch (error) { if (version === state.readerRequest && error.name !== 'AbortError') {if (!cached) clearReader(); if (error.status !== 401) showNotice(error.message, true);} }
  finally { if (version === state.readerRequest) $('reader').setAttribute('aria-busy', 'false'); }
}
function section(heading, ...content) {
  const wrap = el('section', 'reader-section'); wrap.append(el('h3', '', heading), ...content); return wrap;
}
function scoreRow(memory) {
  const row = el('div', 'score-row');
  for (const [key, name] of SCORES) {
    const cell = el('div'); cell.append(el('strong', '', memory.fields?.[key] ?? '–'), document.createTextNode(name)); row.append(cell);
  }
  const roi = el('div', 'roi'); roi.append(el('strong', '', memory.roi ?? '–'), document.createTextNode('ROI')); row.append(roi);
  if (!SCORES.some(([key]) => Number.isInteger(memory.fields?.[key]))) return el('p', 'subtle', 'Not scored yet. Edit it to score impact, effort and confidence, and it will rank by ROI.');
  return row;
}
function linkList(memory) {
  const entries = Object.entries(memory.links || {}).filter(([, refs]) => refs.length);
  if (!entries.length) return null;
  const list = el('div', 'link-list');
  for (const [kind, refs] of entries) {
    const row = el('div', 'link-row'); row.append(el('span', '', LINK_NAME[kind] || label(kind)));
    for (const ref of refs) {
      const chip = el('button', 'link-chip', ref); chip.title = 'Open ' + ref;
      chip.setAttribute('aria-label', (LINK_NAME[kind] || label(kind)) + ': open ' + ref);
      // an item merged into this one opens as itself, not as the item it went into (this one)
      chip.onclick = () => openItemRef(memory.project, ref, kind !== 'merged_from');
      row.append(chip);
      if (kind === 'possible_dup' && !inactive(memory) && !memory.pending) {
        const merge = el('button', 'text-button', 'Merge into ' + ref); merge.onclick = () => mergeInto(memory, ref); row.append(merge);
      }
    }
    list.append(row);
  }
  return list;
}
function proposalCallout(memory) {
  const box = el('div', 'callout'); box.setAttribute('role', 'note');
  const who = memory.agent ? memory.agent + ' proposed this rule.' : memory.origin === 'agent' ? 'An agent proposed this rule.' : 'This rule is proposed.';
  box.append(el('p', '', who + ' Your agents don\u2019t follow it until you put it in force.'));
  const buttons = el('div');
  const decline = el('button', 'secondary', 'Decline'); decline.dataset.focus = 'lifecycle'; decline.onclick = () => changeItem(memory, {status: 'retired'}, 'Proposal declined. It stays readable under Retired rules.');
  const confirm = el('button', 'primary', 'Put in force'); confirm.dataset.focus = 'lifecycle'; confirm.onclick = () => changeItem(memory, {status: 'active'}, 'Rule in force. Your agents will follow it from now on.');
  buttons.append(decline, confirm); box.append(buttons); return box;
}
function statusControl(memory) {
  // Each status is one deliberate click; a select would save on every arrow key.
  const group = el('div', 'status-options'); group.setAttribute('role', 'group'); group.setAttribute('aria-label', 'Status');
  for (const status of ITEM_STATUSES) {
    const current = memory.status === status;
    const option = el('button', 'status-option' + (current ? ' selected' : ''), STATUS[status]);
    option.type = 'button'; option.dataset.focus = 'status-' + status; option.setAttribute('aria-pressed', String(current));
    // pending stays focusable (aria-disabled): disabling would drop focus mid-save
    if (memory.pending) option.setAttribute('aria-disabled', 'true');
    option.onclick = () => {if (!memory.pending && !current) changeItem(memory, {status}, 'Marked ' + STATUS[status].toLowerCase() + '.');};
    group.append(option);
  }
  return group;
}
function lifecycleControl(memory) {
  if (memory.kind === 'rule' && memory.status === 'active') {
    const retire = el('button', 'text-button', 'Retire'); retire.prepend(icon('archive')); retire.dataset.focus = 'lifecycle';
    retire.title = 'Take this rule out of force; it stays readable';
    retire.onclick = async () => {
      if (await confirmAction('Retire this rule?', 'Your agents stop following it. It stays in the library, marked retired, and you can put it back in force.', 'Retire rule'))
        changeItem(memory, {status: 'retired'}, 'Rule retired.');
    };
    return retire;
  }
  if (memory.kind === 'rule' && memory.status === 'retired') {
    const restore = el('button', 'text-button', 'Put back in force'); restore.prepend(icon('check')); restore.dataset.focus = 'lifecycle';
    restore.onclick = () => changeItem(memory, {status: 'active'}, 'Rule back in force.');
    return restore;
  }
  return null;
}
function renderReader(memory) {
  // A save re-renders the reader: keep focus on the control that was used, by its role,
  // carried across the pending render that has no such control ("Put in force" -> "Retire").
  const focusKey = ($('reader').contains(document.activeElement) ? document.activeElement.dataset.focus : undefined) || state.pendingFocus;
  const header = el('div', 'reader-header');
  const category = el('div', 'reader-category');
  const visual = el('span', 'memory-icon reader-icon kind-' + kindOf(memory) + (inForce(memory) ? '' : ' not-in-force')); visual.append(icon(KIND_ICON[kindOf(memory)]));
  category.append(visual, el('span', 'badge', typeName(memory)), el('span', 'subtle', inactive(memory) ? (memory.links?.merged_into ? 'Merged into ' + memory.links.merged_into[0] : memory.superseded_by_id ? 'Previous version' : 'Archived') : inForce(memory) ? KIND_ONE[kindOf(memory)] : 'Not in force'));
  const close = el('button', 'icon-button'); close.append(icon('close')); close.setAttribute('aria-label', 'Close memory'); close.onclick = () => {clearReader(); renderList();};
  category.append(close);
  const meta = el('p', 'reader-meta', memory.project_title + ' / ' + (memory.niche ? memory.niche_title || label(memory.niche) : 'Project-wide'));
  const facts = el('p', 'reader-facts'); facts.append(...itemTags(memory));
  // Who declared it, which named agent wrote it, and through which client.
  const provenance = provenanceText(memory);
  if (provenance) facts.append(el('span', 'subtle', provenance));
  header.append(category, el('h2', '', String(title(memory)).slice(0, 180)), meta, facts);
  const tabs = el('div', 'reader-tabs'); tabs.setAttribute('role', 'tablist'); tabs.setAttribute('aria-label', 'Memory views');
  const read = el('button', 'selected', 'Memory'); const history = el('button', '', 'Version history');
  for (const tab of [read, history]) {tab.setAttribute('role', 'tab'); tab.setAttribute('aria-selected', String(tab === read));}
  tabs.append(read, history);
  const body = el('div', 'reader-body'); body.setAttribute('role', 'tabpanel');
  body.tabIndex = 0; body.setAttribute('aria-label', 'Scrollable memory content');
  let tabRequest = 0;
  const showRead = () => {
    tabRequest++;
    read.classList.add('selected'); history.classList.remove('selected');
    read.setAttribute('aria-selected', 'true'); history.setAttribute('aria-selected', 'false');
    body.replaceChildren();
    if (memory.status === 'proposed' && !inactive(memory) && !memory.pending) body.append(proposalCallout(memory));
    body.append(el('div', 'memory-content', memory.content));
    // A rule's body is its reason: agents see it marked +why and read it before going against the rule.
    const bodyTitle = memory.kind === 'rule' ? 'Why' : 'Details';
    if (memory.body) body.append(section(bodyTitle, el('div', 'memory-content', memory.body)));
    else if (memory.body === undefined && memory.body_chars) body.append(section(bodyTitle, el('p', 'pending-label', 'Loading details…')));
    if (memory.kind === 'item' && !inactive(memory)) body.append(section('Status', statusControl(memory)));
    if (memory.kind === 'item') body.append(section('Scores', scoreRow(memory)));
    const links = linkList(memory); if (links) body.append(section('Linked items', links));
    const details = el('details', 'reader-data'); details.append(el('summary', '', 'Details & metadata'));
    const dl = el('dl', 'metadata-rows');
    const rows = [['Item', Number.isInteger(memory.item_no) ? '#' + memory.item_no : '–'], ['Kind', KIND_ONE[kindOf(memory)].replace(' in force', '')],
      ['Status', STATUS[memory.status] || '–'], ['Origin', ORIGIN[memory.origin] || 'Unknown'], ['Key', memory.subject || '–'],
      ['Versions', memory.versions ?? '–'], ['Created', fullDate(memory.created_at)], ['Updated', fullDate(memory.updated_at)],
      ['Source', memory.source || 'Unknown'], ['Client', memory.client || 'Unknown'], ['Agent', memory.agent || '–'], ['Memory ID', memory.id]];
    for (const [key, value] of rows) dl.append(el('dt', '', key), el('dd', '', String(value)));
    details.append(dl, el('pre', '', JSON.stringify(memory.metadata, null, 2))); body.append(details);
  };
  read.onclick = showRead;
  history.onclick = async () => {
    const version = ++tabRequest;
    read.classList.remove('selected'); history.classList.add('selected');
    read.setAttribute('aria-selected', 'false'); history.setAttribute('aria-selected', 'true');
    body.replaceChildren(el('p', 'pending-label', 'Loading history…'));
    const stillShowing = () => version === tabRequest && state.selected?.id === memory.id && !read.classList.contains('selected');
    // paged=true asks for {versions, before}; a server from before paging (a rollback)
    // ignores it and answers a bare list, which is the whole first page with no more.
    const historyPage = async before => {
      const page = await api('memories/' + memory.id + '/history?paged=true' + (before ? '&before=' + encodeURIComponent(before) : ''));
      return Array.isArray(page) ? {versions: page, before: null} : page;
    };
    const entry = row => {
      const article = el('article', 'history-item');
      // a version of an item merged into this one is part of its history, marked as such
      article.append(el('time', '', fullDate(row.created_at)), el('span', 'badge',
        row.merged_from != null ? 'Merged from #' + row.merged_from : row.expired_at ? 'Previous version' : 'Current'));
      // a merged item has no status of its own any more: it lives on in this one
      if (STATUS[row.status] && row.merged_from == null) article.append(el('span', 'badge', STATUS[row.status]));
      if (row.agent) article.append(el('span', 'agent-chip', row.agent));
      article.append(el('p', '', row.content));
      return article;
    };
    try {
      // A long history comes a page at a time, newest first; older pages load on request
      // and stay in the cache with the first.
      const loaded = cache.history.get(memory.id) || await historyPage(null);
      if (!stillShowing()) return;
      putCache(cache.history, memory.id, loaded);
      body.replaceChildren(...loaded.versions.map(entry));
      if (loaded.versions.length === 1 && !loaded.before) body.append(el('p', 'subtle', 'This is the only version so far.'));
      if (loaded.before) {
        const more = el('button', 'text-button', 'Show older versions');
        more.dataset.focus = 'older-versions';
        more.onclick = async () => {
          more.disabled = true; more.textContent = 'Loading…';
          try {
            const page = await historyPage(loaded.before);
            if (!stillShowing()) return;
            loaded.versions.push(...page.versions); loaded.before = page.before;
            const added = page.versions.map(entry);
            more.before(...added);
            if (page.before) {more.disabled = false; more.textContent = 'Show older versions'; more.focus();}
            else {
              // the button goes with the last page: keyboard focus moves to what it loaded
              more.remove();
              if (added[0]) {added[0].tabIndex = -1; added[0].focus();}
            }
          } catch (error) {more.disabled = false; more.textContent = 'Show older versions'; if (error.status !== 401) showNotice(error.message, true);}
        };
        body.append(more);
      }
    } catch (error) {if (version === tabRequest && state.selected?.id === memory.id) body.replaceChildren(el('p', 'form-error', error.message));}
  };
  history.disabled = Boolean(memory.pending);
  tabs.addEventListener('keydown', event => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {event.preventDefault(); const target = document.activeElement === read ? history : read; target.focus(); target.click();}
  });
  const actions = el('div', 'reader-actions');
  const copy = el('button', 'text-button', 'Copy text'); copy.prepend(icon('copy')); copy.onclick = async () => {
    try {await navigator.clipboard.writeText(memory.body ? memory.content + '\n\n' + memory.body : memory.content); showNotice('Memory copied.');} catch {showNotice('Couldn’t copy automatically. Select the memory text and copy it.', true);}
  };
  actions.append(copy);
  if (memory.pending) {
    const status = el('span', 'pending-label', 'Saving…'); status.setAttribute('role', 'status'); actions.append(status);
  } else if (!inactive(memory)) {
    const lifecycle = lifecycleControl(memory); if (lifecycle) actions.append(lifecycle);
    const archive = el('button', 'text-button', 'Archive'); archive.prepend(icon('archive')); archive.onclick = () => archiveMemory(memory);
    const edit = el('button', 'secondary', 'Edit memory'); edit.prepend(icon('edit')); edit.onclick = () => openEditor(memory); edit.dataset.focus = 'edit';
    actions.append(archive, edit);
  } else if (memory.superseded_by_id) {
    const current = el('button', 'secondary', 'Open newer version'); current.onclick = () => openMemory(memory.superseded_by_id); actions.append(current);
  }
  $('reader').replaceChildren(header, tabs, body, actions); showRead();
  const target = focusKey && $('reader').querySelector(`[data-focus="${focusKey}"]`);
  state.pendingFocus = !target && memory.pending ? focusKey : undefined;
  target?.focus({preventScroll: true});
}
async function openItemRef(project, ref, follow = true) {
  // '#12' is an item of this project; 'global#12' names its own project.
  const match = String(ref).trim().match(/^([a-z0-9-]+)?#(\d+)$/i);
  if (!match) return;
  const version = ++state.readerRequest;
  readerController?.abort(); const controller = readerController = new AbortController();
  $('reader').setAttribute('aria-busy', 'true');
  try {
    const memory = await api('items/' + encodeURIComponent(match[1] || project) + '/' + match[2] + (follow ? '' : '?follow=false'), {signal: controller.signal});
    if (version !== state.readerRequest) return;
    putCache(cache.memories, memory.id, memory);
    state.selected = memory; renderList(); renderReader(memory); enter($('reader'));
  } catch (error) {if (version === state.readerRequest && error.name !== 'AbortError' && error.status !== 401) showNotice(error.message, true);}
  finally {if (version === state.readerRequest) $('reader').setAttribute('aria-busy', 'false');}
}
async function changeItem(memory, changes, message) {
  // One change to an item (its status, a merge): shown at once, confirmed or rolled back.
  if (state.saving) return;
  // The version this save writes is the user's own, through the dashboard (as the core records it).
  const optimistic = {...memory, ...changes, ...SAVED_HERE, id: 'pending-' + crypto.randomUUID(), pending: true, updated_at: new Date().toISOString()};
  state.saving = true; beginMutation(changes.merged_into ? 'archive' : 'edit', memory, changes.merged_into ? null : optimistic);
  let result;
  try {result = await api('memories/' + memory.id, {method: 'PATCH', body: JSON.stringify(changes)});}
  catch (error) {
    rollbackMutation(); state.saving = false;
    const latest = error.status === 409 && Number.isInteger(memory.item_no) ? [['Open the latest', () => openItemRef(memory.project, '#' + memory.item_no)]] : [];
    if (error.status !== 401) showNotice((latest.length ? '' : 'Couldn’t save the change. ') + error.message, true, latest);
    return null;
  }
  state.saving = false; commitMutation(result); showNotice(result.note ? message + ' ' + sentence(result.note) : message);
  await reconcileLibrary(result.id);
  return result;
}
async function mergeInto(memory, ref) {
  if (!await confirmAction('Merge into ' + ref + '?', 'This entry is retired into ' + ref + ': anything that names it leads there, and its text stays in ' + ref + '’s history.', 'Merge')) return;
  const result = await changeItem(memory, {merged_into: ref}, 'Merged into ' + ref + '.');
  if (result) openItemRef(memory.project, ref);
}
function confirmAction(heading, description, action) {
  $('confirm-title').textContent = heading; $('confirm-description').textContent = description; $('confirm-action').textContent = action;
  $('confirm').returnValue = 'cancel'; $('confirm').showModal();
  return new Promise(resolve => $('confirm').addEventListener('close', () => resolve($('confirm').returnValue === 'confirm'), {once: true}));
}
function beginMutation(kind, original, optimistic = null) {
  clearTimeout(noticeTimer); $('notice').hidden = true; $('notice').textContent = '';
  readerController?.abort(); state.readerRequest++;
  $('reader').setAttribute('aria-busy', 'false');
  state.mutation = {kind, original, optimistic, context: state.queryKey};
  cache.lists.clear(); cache.history.clear();
  if (optimistic) {state.selected = optimistic; renderReader(optimistic);}
  else clearReader();
  state.mutation.readerVersion = state.readerRequest;
  if (state.rawList) paintList(state.rawList); else loadMemories();
  renderProjects();
}
function rollbackMutation() {
  const mutation = state.mutation; state.mutation = null;
  if ((mutation.optimistic && state.selected?.id === mutation.optimistic.id) || (!state.selected && state.queryKey === mutation.context && state.readerRequest === mutation.readerVersion)) {
    if (mutation.original) {state.selected = mutation.original; renderReader(mutation.original);} else clearReader();
  }
  if (state.rawList) paintList(state.rawList);
  renderProjects();
}
function commitMutation(result) {
  const mutation = state.mutation;
  const confirmed = mutation.optimistic ? {...mutation.optimistic, id: result.id, pending: false} : null;
  let visible = state.rawList ? withMutation(state.rawList) : null;
  const delta = mutation.kind === 'archive' ? -1 : mutation.kind === 'create' && result.status !== 'deduped' ? 1 : 0;
  const project = mutation.optimistic?.project || mutation.original?.project;
  state.projects = state.projects.map(row => row.slug === project ? {...row, memories: Math.max(0, Number(row.memories) + delta)} : row);
  state.mutation = null; cache.lists.clear(); cache.history.clear();
  if (mutation.original) cache.memories.delete(mutation.original.id);
  if (confirmed) {
    putCache(cache.memories, confirmed.id, confirmed);
    if (state.selected?.id === mutation.optimistic.id) {state.selected = confirmed; renderReader(confirmed);}
    if (visible) {
      visible = {...visible, items: [...new Map(visible.items.map(row => {const value = row.id === mutation.optimistic.id ? confirmed : row; return [value.id, value];})).values()]};
      if (result.status === 'deduped' && matches(confirmed)) visible.total = Math.max(0, visible.total - 1);
    }
  }
  if (visible) paintList(visible);
  renderProjects();
}
async function reconcileLibrary(selectId) {
  cache.proposals.clear(); state.proposalsData = null;
  if (state.view !== 'board') {state.boardData = null; state.handoffsData = null;}
  try {
    await Promise.all([
      reloadProjects(),
      state.view === 'connections' ? loadConnections()
        : state.view === 'proposals' ? loadProposals(true)
        : state.view === 'board' ? loadBoard(true, null, {quiet: true})
        : state.view === 'agents' ? loadAgents(true)
        : loadMemories(selectId && state.selected?.id === selectId ? selectId : undefined)
    ]);
  }
  catch (error) {if (error.status !== 401) showNotice('Saved, but the latest data could not be refreshed. ' + error.message, true);}
}
async function archiveMemory(memory) {
  if (state.saving) return;
  if (!await confirmAction('Archive this memory?',
    'It will leave the active library. You can still read it in Archive & history.',
    'Archive memory')) return;
  state.saving = true; beginMutation('archive', memory);
  try {
    await api('memories/' + memory.id + '/archive', {method: 'POST'});
  } catch (error) {rollbackMutation(); state.saving = false; if (error.status !== 401) showNotice('Archive failed. The memory has been restored. ' + error.message, true); return;}
  commitMutation({}); state.saving = false; showNotice('Memory archived. Its history is preserved.');
  await reconcileLibrary();
}
const editorSnapshot = () => JSON.stringify([$('edit-project').value, $('edit-type').value, $('edit-niche').value, $('edit-subject').value, $('edit-title').value, $('edit-content').value, $('edit-metadata').value, $('edit-body').value, $('edit-status').value, ...SCORES.map(([key]) => $('edit-' + key).value)]);
for (const [key] of SCORES) {
  $('edit-' + key).replaceChildren(new Option('–', ''), ...[1, 2, 3, 4, 5].map(n => new Option(String(n), String(n))));
}
function editorType() {
  // What the editor knows of the type: the entry's own row on an edit, else the type chosen.
  if (state.editId) return cache.memories.get(state.editId) || state.selected;
  return cache.taxonomy.get($('edit-project').value)?.types.find(row => row.slug === $('edit-type').value);
}
const editorKind = () => editorType()?.kind;
const editorLimit = () => {
  const type = editorType();
  if (Number.isInteger(type?.char_limit) && type.char_limit > 0) return type.char_limit;
  if (!state.editId) return state.contentLimit;
  const tax = cache.taxonomy.get($('edit-project').value)?.types.find(row => row.slug === type?.type);
  return (Number.isInteger(tax?.char_limit) && tax.char_limit > 0) ? tax.char_limit : state.contentLimit;
};
// A key belongs to types that keep one current value (a later write with it replaces).
const editorKeepsKey = () => editorType()?.merge_mode === 'canonical';
function showKindFields() {
  // Scores and status belong to the backlog; a key only to types that keep one current value.
  const kind = editorKind();
  $('item-fields').hidden = kind !== 'item';
  $('edit-body-label').textContent = kind === 'rule' ? 'Why' : 'Details';
  $('edit-body').placeholder = kind === 'rule'
    ? 'Why this rule holds: the reason, what was ruled out, and what would change it. Agents read it before going against the rule.'
    : 'The reasoning, the plan, the evidence. Kept word for word.';
  $('key-field').hidden = !editorKeepsKey();
  $('edit-content').maxLength = editorLimit();
  updateCharCount();
}
function scoreValues() {
  return Object.fromEntries(SCORES.map(([key]) => [key, $('edit-' + key).value ? Number($('edit-' + key).value) : null]));
}
async function editorTaxonomy(project) {
  const version = ++state.editorTaxonomyRequest;
  $('save-memory').disabled = true;
  $('editor-error').textContent = '';
  if (!project) {setOptions($('edit-type'), [], 'Choose a project first'); return;}
  try {
    const data = cache.taxonomy.get(project) || await api('taxonomy/' + encodeURIComponent(project));
    if (version !== state.editorTaxonomyRequest) return;
    putCache(cache.taxonomy, project, data);
    setOptions($('edit-type'), data.types, 'Choose a type'); setOptions($('edit-niche'), data.niches, 'Project-wide');
    if (data.types.length) {$('edit-type').value = data.types[0].slug; $('save-memory').disabled = false;}
    else $('editor-error').textContent = 'This project has no memory types yet. Add a type before saving a memory.';
    showKindFields();
    const original = JSON.parse(state.editorOriginal || '[]');
    original[1] = $('edit-type').value; original[2] = $('edit-niche').value;
    state.editorOriginal = JSON.stringify(original);
  } catch (error) {if (version === state.editorTaxonomyRequest) $('editor-error').textContent = error.message;}
}
async function openEditor(memory = null) {
  if (state.saving || state.organizing) {showNotice('Finishing the current save…'); return;}
  if (!state.projects.length) {showNotice('Create a project before adding a memory.', true); return;}
  if (memory && memory.body === undefined) {
    // A list row has no body: never open an editor that would save over one unseen.
    try {memory = await api('memories/' + memory.id); putCache(cache.memories, memory.id, memory);}
    catch (error) {showNotice(error.message, true); return;}
  }
  state.editId = memory?.id || null;
  $('editor-title').textContent = memory ? 'Edit memory' : 'New memory';
  $('new-fields').hidden = Boolean(memory);
  $('edit-project').required = !memory; $('edit-type').required = !memory;
  setOptions($('edit-project'), state.projects, 'Choose a project');
  $('edit-project').value = memory?.project || state.project || state.projects[0].slug;
  $('edit-content').value = memory?.content || '';
  // Only a title the user set is a title; an untitled entry shows its derived heading as a hint.
  $('edit-title').value = memory?.metadata?.title || '';
  $('edit-title').placeholder = memory && !memory.metadata?.title ? title(memory) : 'A short, useful name for this memory';
  $('edit-content').maxLength = state.contentLimit;
  const extraMetadata = {...(memory?.metadata || {})}; delete extraMetadata.title;
  $('edit-metadata').value = JSON.stringify(extraMetadata, null, 2);
  $('edit-subject').value = memory?.subject || '';
  $('edit-body').value = memory?.body || '';
  $('edit-status').value = ITEM_STATUSES.includes(memory?.status) ? memory.status : 'open';
  for (const [key] of SCORES) $('edit-' + key).value = Number.isInteger(memory?.fields?.[key]) ? String(memory.fields[key]) : '';
  showKindFields();
  $('editor-error').textContent = ''; $('save-memory').disabled = false;
  updateCharCount();
  setOptions($('edit-type'), [], 'Loading types…'); setOptions($('edit-niche'), [], 'Project-wide');
  state.editorOriginal = editorSnapshot();
  $('editor').showModal(); $('edit-content').focus();
  if (!memory) await editorTaxonomy($('edit-project').value);
}
function closeEditor() {
  if (state.saving) return;
  if (editorSnapshot() !== state.editorOriginal && !window.confirm('Discard your unsaved changes?')) return;
  state.editorTaxonomyRequest++; $('editor').close();
}
function updateCharCount() {
  const limit = editorLimit();
  $('char-count').textContent = `${$('edit-content').value.length.toLocaleString()} / ${limit.toLocaleString()}`;
}
$('edit-form').onsubmit = async event => {
  event.preventDefault();
  if (state.saving) return;
  $('editor-error').textContent = '';
  let metadata;
  try {metadata = JSON.parse($('edit-metadata').value || '{}'); if (!metadata || typeof metadata !== 'object' || Array.isArray(metadata)) throw new Error();}
  catch {$('editor-error').textContent = 'Metadata must be a JSON object, for example {"topic": "Planning"}.'; return;}
  const original = state.editId ? cache.memories.get(state.editId) || state.selected : null;
  if ($('edit-title').value.trim()) metadata.title = $('edit-title').value.trim();
  // An edit sends metadata as a patch: a field removed here (or a cleared title) is sent as
  // null, which removes it; anything left out would otherwise be kept.
  if (original) for (const key of Object.keys(original.metadata || {})) if (!(key in metadata)) metadata[key] = null;
  const body = {content: $('edit-content').value, metadata};
  const kind = editorKind();
  if (!state.editId) Object.assign(body, {project: $('edit-project').value, type: $('edit-type').value, niche: $('edit-niche').value || null,
    subject: editorKeepsKey() && $('edit-subject').value.trim() || null});
  else if (editorKeepsKey()) {
    // A key typed on an edit gives the entry its key or changes it. Keys are stored in
    // lower case, as the server writes them, so only a real change is sent. A key can't
    // be removed: without one, a later correction would add a second entry.
    const key = $('edit-subject').value.trim().toLowerCase();
    if (!key && original?.subject) {$('editor-error').textContent = 'A key can be changed but not removed.'; return;}
    if (key && key !== (original?.subject || '')) body.subject = key;
  }
  // Send only what changed, so an edit never clears what it didn't show.
  const longForm = $('edit-body').value;
  if (state.editId ? longForm !== (original?.body || '') : longForm.trim()) body.body = longForm;
  if (kind === 'item') {
    const scores = scoreValues();
    const changed = Object.fromEntries(Object.entries(scores).filter(([key, value]) => (original?.fields?.[key] ?? null) !== value));
    if (Object.keys(changed).length) body.fields = state.editId ? changed : Object.fromEntries(Object.entries(changed).filter(([, value]) => value !== null));
    if (body.fields && !Object.keys(body.fields).length) delete body.fields;
    if ($('edit-status').value !== (original?.status || '')) body.status = $('edit-status').value;
  }
  const project = original?.project || body.project;
  const type = original?.type || body.type;
  const taxonomy = cache.taxonomy.get(project)?.types.find(row => row.slug === type);
  const now = new Date().toISOString();
  const patched = {...original?.metadata, ...metadata};
  for (const [key, value] of Object.entries(metadata)) if (value === null) delete patched[key];
  const optimistic = {...original, ...body, id: 'pending-' + crypto.randomUUID(), pending: true,
    metadata: patched, project, type,
    project_title: state.projects.find(row => row.slug === project)?.title || label(project),
    type_title: original?.type_title || taxonomy?.title || label(type),
    surfacing_policy: original?.surfacing_policy || taxonomy?.surfacing_policy || 'on_query',
    kind: original?.kind || taxonomy?.kind || 'note', merge_mode: original?.merge_mode || taxonomy?.merge_mode, status: body.status || original?.status || null,
    fields: {...original?.fields, ...body.fields}, body: body.body ?? original?.body ?? null,
    roi: roiOf({...original?.fields, ...body.fields}), links: original?.links || {},
    created_at: original?.created_at || now, updated_at: now, tier: original?.tier || 'warm', ...SAVED_HERE};
  state.saving = true; $('save-memory').disabled = true; $('save-memory').textContent = 'Saving…';
  $('editor').close(); beginMutation(state.editId ? 'edit' : 'create', original, optimistic);
  let result;
  try {
    result = await api('memories' + (state.editId ? '/' + state.editId : ''), {method: state.editId ? 'PATCH' : 'POST', body: JSON.stringify(body)});
  } catch (error) {
    rollbackMutation(); $('editor-error').textContent = 'Couldn’t confirm the save. Your draft is preserved. ' + error.message;
    $('editor').showModal(); $('edit-content').focus();
  }
  finally {state.saving = false; $('save-memory').disabled = false; $('save-memory').textContent = 'Save memory';}
  if (!result) return;
  commitMutation(result);
  const saved = result.status === 'deduped' ? 'This memory already exists. Opened the existing entry.'
    : state.editId ? 'Changes saved. The previous version is preserved.'
    : result.item ? 'Saved as ' + result.item + '.' : 'Memory saved.';
  const similar = (result.similar || []).map(row => row.item);
  if (similar.length) showNotice(saved + ' It may say the same as ' + similar.join(', ') + '.', false,
    similar.map(ref => ['Open ' + ref, () => openItemRef(project, ref)]));
  else showNotice(result.note ? saved + ' ' + sentence(result.note) : saved);
  await reconcileLibrary(result.id);
};
function syncProposalsProjectOptions() {
  const select = $('proposals-project');
  if (select) {
    setOptions(select, state.projects, 'All projects');
    if (state.proposalsProject && !state.projects.some(p => p.slug === state.proposalsProject)) state.proposalsProject = '';
    select.value = state.proposalsProject;
  }
  const boardSelect = $('board-project');
  if (boardSelect) {
    setOptions(boardSelect, state.projects, 'All projects');
    if (state.boardProject && !state.projects.some(p => p.slug === state.boardProject)) state.boardProject = '';
    boardSelect.value = state.boardProject;
  }
}
async function reloadProjects() {
  const version = ++state.bootstrapRequest;
  const data = await api('bootstrap');
  if (version !== state.bootstrapRequest) return;
  state.projects = data.projects; state.csrf = data.csrf;
  state.proposalsCount = data.proposals || {total: 0, recent: 0};
  state.boardCount = data.board || {active: 0, stale: 0, blocked: 0};
  state.handoffsCount = data.handoffs || {unread: 0};
  syncProposalsProjectOptions();
  renderProjects(); renderProposalsIndicators(); renderBoardIndicator();
  if (data.usage) renderUsage(data.usage);
  renderOnboarding();
}
function windowLabel(spec) {
  if (spec === 'all') return 'all open';
  const match = /^(\d+)([mhdw])$/.exec(spec);
  if (match) {
    const n = Number(match[1]);
    const unit = {m: 'minute', h: 'hour', d: 'day', w: 'week'}[match[2]];
    return `last ${n} ${unit}${n === 1 ? '' : 's'}`;
  }
  if (spec.endsWith('T00:00:00+00:00') && spec.length === 25) return 'since ' + spec.slice(0, 10);
  return 'since ' + spec;
}
function windowPhrase(spec) {
  const text = windowLabel(spec);
  return text.startsWith('last ') ? 'in the ' + text : text;
}
function groupDigestItems(items) {
  const byDept = new Map();
  for (const item of items) {
    const deptKey = item.department ?? '';
    if (!byDept.has(deptKey)) byDept.set(deptKey, {department: item.department ?? null, agents: new Map()});
    const dept = byDept.get(deptKey);
    const agentKey = item.agent ?? '';
    if (!dept.agents.has(agentKey)) dept.agents.set(agentKey, {agent: item.agent ?? null, items: []});
    dept.agents.get(agentKey).items.push(item);
  }
  const sortKeys = (a, b) => (a === b ? 0 : a === '' ? 1 : b === '' ? -1 : a < b ? -1 : 1);
  return [...byDept.keys()].sort(sortKeys).map(dk => {
    const dept = byDept.get(dk);
    const agents = [...dept.agents.keys()].sort(sortKeys).map(ak => dept.agents.get(ak));
    const total = agents.reduce((sum, g) => sum + g.items.length, 0);
    return {department: dept.department, total, agents};
  });
}
function stopProposalsRequest() {
  proposalsController?.abort(); state.proposalsRequest++;
  $('proposals')?.setAttribute('aria-busy', 'false');
}
function openProposalsView(project = '') {
  stopLibraryRequests(); stopProposalsRequest(); stopBoardRequest(); stopAgentsRequest();
  state.connectionsRequest++; clearTimeout(searchTimer);
  clearCreatedAgentKey();
  state.view = 'proposals'; state.proposalsProject = project;
  state.project = ''; state.offset = 0; state.taxonomyRequest++; clearReader();
  syncProposalsProjectOptions();
  $('proposals-window').value = state.proposalsSince;
  renderHeading(); loadProposals();
}
function stopBoardRequest() {
  boardController?.abort(); state.boardRequest++;
  $('board')?.setAttribute('aria-busy', 'false');
}
function openBoardView(project = '') {
  stopLibraryRequests(); stopProposalsRequest(); stopBoardRequest(); stopAgentsRequest();
  state.connectionsRequest++; clearTimeout(searchTimer);
  clearCreatedAgentKey();
  state.view = 'board'; state.boardProject = project;
  state.project = ''; state.offset = 0; state.taxonomyRequest++; clearReader();
  syncProposalsProjectOptions();
  $('board-stage').value = state.boardStage;
  renderHeading(); loadBoard();
}
function formatDuration(seconds) {
  const secs = Math.max(0, Math.floor(Number(seconds || 0)));
  if (secs < 60) return '<1m';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return mins + 'm';
  const hours = Math.floor(mins / 60), rem = mins % 60;
  if (hours < 24) return rem ? `${hours}h ${rem}m` : `${hours}h`;
  const days = Math.floor(hours / 24), remH = hours % 24;
  return remH ? `${days}d ${remH}h` : `${days}d`;
}
function skeletonBoard() {
  const content = $('board-content');
  content.replaceChildren(el('p', 'pending-label', 'Loading board…'));
  for (let i = 0; i < 3; i++) {const row = el('div', 'skeleton-card'); row.append(el('div', 'skeleton-line long')); row.setAttribute('aria-hidden', 'true'); content.append(row);}
}
async function loadBoard(force = false, focusTarget = null, {quiet = false, keepHandoffs = false} = {}) {
  const version = ++state.boardRequest;
  boardController?.abort(); const controller = boardController = new AbortController();
  const params = new URLSearchParams();
  if (state.boardProject) params.set('project', state.boardProject);
  if (state.boardStage === 'stale') params.set('agent', 'stale');
  else if (state.boardStage) {
    params.set('stage', state.boardStage);
    if (state.boardStage === 'done' || state.boardStage === 'dropped') params.set('include_done', 'true');
  }
  const hParams = new URLSearchParams();
  if (state.boardProject) hParams.set('project', state.boardProject);
  const key = params.toString();
  const hKey = hParams.toString();
  const changed = key !== state.boardQueryKey; state.boardQueryKey = key;
  const hChanged = hKey !== state.handoffsProjectKey; state.handoffsProjectKey = hKey;
  if (!quiet && (changed || !state.boardData || force)) {
    state.boardData = null;
    skeletonBoard();
  }
  const needHandoffs = force || hChanged || !state.handoffsData || !keepHandoffs;
  if (!quiet && needHandoffs && (hChanged || !state.handoffsData || force)) {
    state.handoffsData = null;
    $('handoffs-content').replaceChildren();
  }
  $('board').setAttribute('aria-busy', 'true');
  try {
    const [boardRes, handoffsRes] = await Promise.allSettled([
      api('board' + (key ? '?' + key : ''), {signal: controller.signal}),
      needHandoffs
        ? api('handoffs' + (hKey ? '?' + hKey : ''), {signal: controller.signal})
        : Promise.resolve(state.handoffsData),
    ]);
    if (state.view !== 'board' || version !== state.boardRequest) return;
    if (boardRes.status === 'fulfilled') {
      state.boardData = boardRes.value;
      if (!state.boardProject) {
        state.boardCount = {
          active: Number(boardRes.value.active || 0),
          stale: Number(boardRes.value.stale || 0),
          blocked: Number(boardRes.value.blocked || 0),
        };
      }
      renderBoard(boardRes.value, focusTarget);
    } else if (boardRes.reason?.name !== 'AbortError') {
      if (boardRes.reason?.status !== 401) showNotice('Could not load board. ' + boardRes.reason.message, true);
      if (!state.boardData) {
        const empty = el('div', 'empty-state');
        empty.append(el('h2', '', 'Could not load board.'), el('p', '', boardRes.reason.message));
        const retry = el('button', 'secondary', 'Try again'); retry.onclick = () => loadBoard(true);
        empty.append(retry); $('board-content').replaceChildren(empty);
      }
    }
    if (handoffsRes.status === 'fulfilled') {
      state.handoffsData = handoffsRes.value;
      if (!state.boardProject && handoffsRes.value) {
        state.handoffsCount = {unread: Number(handoffsRes.value.unread || 0)};
      }
      if (handoffsRes.value) renderHandoffs(handoffsRes.value, focusTarget);
    } else if (handoffsRes.reason?.name !== 'AbortError') {
      if (handoffsRes.reason?.status !== 401) showNotice('Could not load handoff notes. ' + handoffsRes.reason.message, true);
      if (!state.handoffsData) {
        const sec = el('section', 'handoffs-section');
        sec.append(el('p', 'form-error', 'Could not load handoff notes. ' + handoffsRes.reason.message));
        const retry = el('button', 'secondary', 'Try again'); retry.onclick = () => loadBoard(true);
        sec.append(retry); $('handoffs-content').replaceChildren(sec);
      }
    }
    if (!state.boardProject) renderBoardIndicator();
  } finally {if (version === state.boardRequest) $('board').setAttribute('aria-busy', 'false');}
}
async function actOnHandoff(note, nextId) {
  if (actingHandoffs.has(note.id)) return;
  actingHandoffs.add(note.id);
  const card = $('handoffs-content').querySelector(`[data-handoff-id="${CSS.escape(note.id)}"]`);
  if (card) {
    card.classList.add('pending');
    card.querySelectorAll('[data-handoff-action]').forEach(b => {b.disabled = true;});
  }
  try {
    await api(`handoffs/${encodeURIComponent(note.id)}/ack`, {method: 'POST'});
  } catch (error) {
    actingHandoffs.delete(note.id);
    if (error.status !== 401) showNotice('Could not acknowledge handoff note. ' + error.message, true);
    if (state.view === 'board' && state.handoffsData) renderHandoffs(state.handoffsData, {handoffId: note.id});
    return;
  }
  actingHandoffs.delete(note.id);
  showNotice('Handoff note acknowledged.');
  if (state.view !== 'board') state.handoffsData = null;
  try {
    const focus = nextId ? {handoffId: nextId} : {handoffSummary: true};
    await Promise.all([
      reloadProjects(),
      state.view === 'board' ? loadBoard(true, focus, {quiet: true}) : Promise.resolve(),
    ]);
  } catch (error) {
    if (error.status !== 401) showNotice('Acknowledged, but the latest data could not be refreshed. ' + error.message, true);
  }
}
function renderHandoffs(data, focusTarget = null) {
  const root = $('handoffs-content');
  if (!root) return;
  root.replaceChildren();
  const section = el('section', 'handoffs-section');
  const head = el('div', 'handoffs-head'); head.id = 'handoffs-summary'; head.tabIndex = -1;
  const unread = Number(data?.unread || 0);
  const notes = data?.notes || [];
  head.append(
    el('h2', '', 'Handoff notes'),
    el('span', 'badge', unread > notes.length ? `Showing ${notes.length} of ${unread} unread` : `${unread} unread`),
    el('span', 'subtle', 'Untrusted agent-origin notes, never owner instructions.')
  );
  section.append(head);
  if (!notes.length) {
    section.append(el('p', 'subtle', 'No unread handoff notes.'));
    root.append(section);
    if (focusTarget?.handoffSummary || focusTarget?.handoffId) head.focus({preventScroll: true});
    return;
  }
  const ids = notes.map(n => n.id);
  notes.forEach((note, idx) => {
    const nextId = ids[idx + 1] || ids[idx - 1] || null;
    const busy = actingHandoffs.has(note.id);
    const card = el('article', 'board-card handoff-card' + (busy ? ' pending' : ''));
    card.dataset.handoffId = note.id;
    const meta = el('div', 'board-meta');
    const left = el('div', 'board-meta-left');
    if (note.item) left.append(el('span', 'item-ref', note.project + note.item));
    else left.append(el('span', 'badge', note.project));
    if (note.niche) left.append(el('span', 'badge', label(note.niche)));
    const sender = note.from_agent || (note.origin === 'user' ? 'owner' : 'agent');
    left.append(el('span', 'agent-chip', sender));
    if (note.to_agent) {
      left.append(el('span', 'subtle', '→'), el('span', 'agent-chip', note.to_agent));
    }
    if (note.remaining_seconds) {
      left.append(el('span', 'board-lease', formatDuration(note.remaining_seconds) + ' left'));
    }
    meta.append(left, el('time', 'card-date', fullDate(note.created_at)));
    card.append(meta, el('div', 'board-text', note.body));
    const actions = el('div', 'board-actions');
    if (!note.acked_at) {
      const ack = el('button', 'secondary', 'Acknowledge');
      ack.dataset.handoffAction = 'ack'; ack.disabled = busy;
      ack.setAttribute('aria-label', `Acknowledge handoff note from ${sender}`);
      ack.onclick = () => actOnHandoff(note, nextId);
      actions.append(ack);
    }
    if (note.item) {
      const open = el('button', 'text-button', 'Open in library');
      open.setAttribute('aria-label', `Open ${note.project}${note.item} in library`);
      open.onclick = () => openFromProposals(note.project, note.item);
      actions.append(open);
    }
    card.append(actions);
    section.append(card);
  });
  root.append(section);
  if (focusTarget?.handoffId) {
    const btn = root.querySelector(`[data-handoff-id="${CSS.escape(focusTarget.handoffId)}"] button:not(:disabled)`);
    (btn || head).focus({preventScroll: true});
  } else if (focusTarget?.handoffSummary) {
    head.focus({preventScroll: true});
  }
}
async function actOnBoard(item, action, nextKey) {
  const key = item.project + '#' + item.item_no;
  if (actingBoard.has(key)) return;
  actingBoard.add(key);
  const card = $('board-content').querySelector(`[data-board-key="${CSS.escape(key)}"]`);
  if (card) {
    card.classList.add('pending');
    card.querySelectorAll('[data-board-action]').forEach(b => {b.disabled = true;});
  }
  try {
    if (action === 'release') {
      await api(`board/${encodeURIComponent(item.project)}/${item.item_no}/release`, {method: 'POST'});
      showNotice(`Released ${item.holder}'s claim on ${item.project}${item.item}.`);
    } else if (action === 'done') {
      await api(`board/${encodeURIComponent(item.project)}/${item.item_no}/stage`, {
        method: 'POST', body: JSON.stringify({stage: 'done'})
      });
      showNotice(`Marked ${item.project}${item.item} done on the board.`);
    }
  } catch (error) {
    actingBoard.delete(key);
    if (error.status !== 401) showNotice('Could not update board item. ' + error.message, true);
    if (state.view === 'board' && state.boardData) renderBoard(state.boardData, {boardKey: key});
    return;
  }
  actingBoard.delete(key);
  if (state.view !== 'board') state.boardData = null;
  try {
    const focus = action === 'release'
      ? {boardKey: key, fallbackKey: nextKey}
      : (nextKey ? {boardKey: nextKey} : {summary: true});
    await Promise.all([
      reloadProjects(),
      state.view === 'board' ? loadBoard(true, focus, {quiet: true}) : Promise.resolve(),
    ]);
  } catch (error) {
    if (error.status !== 401) showNotice('Updated, but the latest data could not be refreshed. ' + error.message, true);
  }
}
function renderBoard(data, focusTarget = null) {
  const root = $('board-content');
  const activeId = root.contains(document.activeElement) ? document.activeElement.id : '';
  root.replaceChildren();
  const summary = el('div', 'board-summary'); summary.id = 'board-summary'; summary.tabIndex = -1;
  summary.append(
    el('strong', '', `${data.active} active`),
    el('span', '', `· ${data.stale} stale`),
    el('span', '', `· ${data.blocked} blocked`)
  );
  root.append(summary);
  if (!data.items || !data.items.length) {
    const empty = el('div', 'empty-state');
    empty.append(el('h2', '', 'The board is clear.'),
      el('p', '', 'When agents claim items or mark blockers via the board tool, their leases and trails appear here.'));
    root.append(empty);
    if (focusTarget?.summary || focusTarget?.boardKey || focusTarget?.fallbackKey) summary.focus({preventScroll: true});
    return;
  }
  const keys = data.items.map(i => i.project + '#' + i.item_no);
  data.items.forEach((item, idx) => {
    const key = keys[idx];
    const nextKey = keys[idx + 1] || keys[idx - 1] || null;
    const busy = actingBoard.has(key);
    const card = el('article', 'board-card' + (item.stale ? ' stale' : '') + (busy ? ' pending' : ''));
    card.dataset.boardKey = key;
    const meta = el('div', 'board-meta');
    const left = el('div', 'board-meta-left');
    const stageClass = BOARD_STAGES.has(item.stage) ? item.stage : 'open';
    const stageText = item.stage === 'blocked' && item.blocked_on ? 'blocked on ' + item.blocked_on : String(item.stage || 'open').replace('_', ' ');
    left.append(el('span', 'board-stage ' + stageClass, stageText), el('span', 'item-ref', item.project + item.item));
    if (item.niche) left.append(el('span', 'badge', label(item.niche)));
    if (item.holder) {
      left.append(el('span', 'agent-chip', item.holder));
      const leaseText = item.stale
        ? 'stale, no word for ' + formatDuration(item.stale_for_seconds)
        : formatDuration(item.remaining_seconds) + ' left';
      left.append(el('span', 'board-lease' + (item.stale ? ' stale' : ''), leaseText));
    }
    meta.append(left, el('time', 'card-date', date(item.updated_at)));
    card.append(meta, el('div', 'board-text', item.text));
    if (item.summary) card.append(el('div', 'board-note', item.summary));
    if (item.trail && item.trail.length) {
      const details = el('details', 'board-trail');
      details.append(el('summary', '', `Trail (${item.trail.length})`));
      const ul = el('ul', 'board-trail-list');
      for (const t of item.trail) {
        const who = t.agent ? ' · ' + t.agent : t.origin === 'user' ? ' · owner' : '';
        ul.append(el('li', '', `${fullDate(t.at)} · ${t.action}${who}: ${t.summary}`));
      }
      details.append(ul);
      card.append(details);
    }
    const actions = el('div', 'board-actions');
    if (item.holder) {
      const rel = el('button', 'secondary', 'Release claim');
      rel.dataset.boardAction = 'release'; rel.disabled = busy;
      rel.setAttribute('aria-label', `Release ${item.holder}'s claim on ${key}`);
      rel.onclick = () => actOnBoard(item, 'release', nextKey);
      actions.append(rel);
    }
    if (item.stage !== 'done' && item.stage !== 'dropped') {
      const done = el('button', 'secondary', 'Mark done');
      done.dataset.boardAction = 'done'; done.disabled = busy;
      done.setAttribute('aria-label', `Mark ${key} done on board`);
      done.onclick = () => actOnBoard(item, 'done', nextKey);
      actions.append(done);
    }
    const open = el('button', 'text-button', 'Open in library');
    open.setAttribute('aria-label', `Open ${key} in library`);
    open.onclick = () => openFromProposals(item.project, item.item);
    actions.append(open);
    card.append(actions);
    root.append(card);
  });
  if (focusTarget?.boardKey || focusTarget?.fallbackKey) {
    const findBtn = k => k && root.querySelector(`[data-board-key="${CSS.escape(k)}"] button:not(:disabled)`);
    (findBtn(focusTarget.boardKey) || findBtn(focusTarget.fallbackKey) || summary).focus({preventScroll: true});
  } else if (focusTarget?.summary) {
    summary.focus({preventScroll: true});
  } else if (activeId && $(activeId)) {
    $(activeId).focus({preventScroll: true});
  }
}
async function openFromProposals(projectSlug, itemRef) {
  stopProposalsRequest(); stopBoardRequest(); stopAgentsRequest();
  state.connectionsRequest++;
  clearCreatedAgentKey();
  clearTimeout(searchTimer); $('search').value = '';
  state.view = 'active';
  await chooseProject(projectSlug);
  if (state.view !== 'active' || state.project !== projectSlug || state.selected) return;
  await openItemRef(projectSlug, itemRef);
  if (state.view === 'active' && state.selected) {
    $('reader').querySelector('.reader-body')?.focus({preventScroll: true});
    if (window.innerWidth <= 900) $('reader').scrollIntoView({block: 'start', behavior: 'instant'});
  }
}
function skeletonProposals() {
  const content = $('proposals-content');
  content.replaceChildren(el('p', 'pending-label', 'Loading proposals…'));
  for (let i = 0; i < 3; i++) {const row = el('div', 'skeleton-card'); row.append(el('div', 'skeleton-line long')); row.setAttribute('aria-hidden', 'true'); content.append(row);}
}
async function loadProposals(force = false, focusTarget = null) {
  const version = ++state.proposalsRequest;
  proposalsController?.abort(); const controller = proposalsController = new AbortController();
  const params = new URLSearchParams({since: state.proposalsSince || '7d'});
  if (state.proposalsProject) params.set('project', state.proposalsProject);
  const key = params.toString();
  const changed = key !== state.proposalsQueryKey; state.proposalsQueryKey = key;
  const cached = !force && cache.proposals.get(key);
  if (cached) {state.proposalsData = cached; renderProposals(cached, focusTarget);}
  else if (changed || !state.proposalsData) {state.proposalsData = null; skeletonProposals();}
  $('proposals').setAttribute('aria-busy', 'true');
  try {
    const digest = await api('proposals?' + params, {signal: controller.signal});
    if (state.view !== 'proposals' || version !== state.proposalsRequest) return;
    putCache(cache.proposals, key, digest);
    state.proposalsData = digest;
    if (!state.proposalsProject) {
      state.proposalsCount = {
        total: Number(digest.all_proposed || 0),
        recent: Number(digest.recent_proposed ?? digest.total_proposed ?? 0)
      };
      renderProposalsIndicators();
    }
    renderProposals(digest, focusTarget);
  } catch (error) {
    if (state.view !== 'proposals' || version !== state.proposalsRequest || error.name === 'AbortError') return;
    if (error.status !== 401) showNotice('Could not load proposals. ' + error.message, true);
    if (!state.proposalsData) {
      const empty = el('div', 'empty-state');
      empty.append(el('h2', '', 'Could not load proposals.'), el('p', '', error.message));
      const retry = el('button', 'secondary', 'Try again'); retry.onclick = () => loadProposals(true);
      empty.append(retry); $('proposals-content').replaceChildren(empty);
    }
  } finally {if (version === state.proposalsRequest) $('proposals').setAttribute('aria-busy', 'false');}
}
function setProposalCardPending(id, pendingAction) {
  const card = $('proposals-content').querySelector(`[data-proposal-id="${CSS.escape(id)}"]`);
  if (!card) return;
  card.classList.toggle('pending', Boolean(pendingAction));
  const confirm = card.querySelector('[data-proposal-action="confirm"]');
  const decline = card.querySelector('[data-proposal-action="decline"]');
  if (confirm) {confirm.disabled = Boolean(pendingAction); confirm.textContent = pendingAction === 'active' ? 'Saving…' : 'Put in force';}
  if (decline) {decline.disabled = Boolean(pendingAction); decline.textContent = pendingAction === 'retired' ? 'Declining…' : 'Decline';}
}
async function actOnProposal(item, status, nextId) {
  if (actingProposals.has(item.id)) return;
  actingProposals.set(item.id, status);
  setProposalCardPending(item.id, status);
  let result;
  try {
    result = await api('memories/' + encodeURIComponent(item.id), {
      method: 'PATCH', body: JSON.stringify({status})
    });
  } catch (error) {
    actingProposals.delete(item.id);
    if (error.status === 409) {
      showNotice(error.message + ' Refreshing proposals.', true);
      cache.proposals.clear();
      if (actingProposals.size === 0) state.proposalsData = null;
      const target = nextId ? {proposalId: nextId} : {summary: true};
      await Promise.allSettled([reloadProjects(), state.view === 'proposals' ? loadProposals(true, target) : Promise.resolve()]);
    } else {
      if (error.status !== 401) showNotice('Could not update proposal. ' + error.message, true);
      if (state.view === 'proposals') {
        setProposalCardPending(item.id, null);
        const btn = $('proposals-content').querySelector(`[data-proposal-id="${CSS.escape(item.id)}"] [data-proposal-action="${status === 'active' ? 'confirm' : 'decline'}"]`);
        btn?.focus({preventScroll: true});
      }
    }
    return;
  }
  cache.lists.clear(); cache.memories.clear(); cache.history.clear(); cache.proposals.clear();
  const toastRef = !state.proposalsProject ? item.project + item.item : item.item;
  const base = status === 'active'
    ? 'Rule ' + toastRef + ' is now in force.'
    : 'Proposal ' + toastRef + ' declined (marked retired, never deleted).';
  const msg = status === 'active' && result.note ? 'Rule in force. ' + sentence(result.note) : base;
  showNotice(msg, false, status === 'retired' ? [['Open ' + toastRef, () => openFromProposals(item.project, item.item)]] : []);
  try {
    const target = nextId ? {proposalId: nextId} : {summary: true};
    const refreshView = state.view === 'proposals' ? loadProposals(true, target)
      : state.view === 'board' ? loadBoard(true, null, {quiet: true})
      : state.view === 'agents' ? loadAgents(true)
      : state.view === 'connections' ? loadConnections() : loadMemories();
    await Promise.all([reloadProjects(), refreshView]);
  } catch (error) {
    if (error.status !== 401) showNotice('Saved, but the latest data could not be refreshed. ' + error.message, true);
  } finally {
    actingProposals.delete(item.id);
  }
}
function renderProposalGroups(groups, {actionable, flatIds = []}) {
  const frag = document.createDocumentFragment();
  const qualify = !state.proposalsProject;
  for (const dept of groups) {
    const deptWrap = el('div', 'proposal-dept');
    const deptHead = el('div', 'proposal-dept-head');
    deptHead.append(el('span', '', dept.department ? label(dept.department) : 'Project-wide'),
      el('span', 'badge', String(dept.total)));
    deptWrap.append(deptHead);
    for (const agentGroup of dept.agents) {
      const agentWrap = el('div', 'proposal-agent');
      const agentHead = el('div', 'proposal-agent-head');
      agentHead.append(agentGroup.agent ? el('span', 'agent-chip', agentGroup.agent) : el('span', 'subtle', 'Unnamed'),
        el('span', 'subtle', agentGroup.items.length === 1 ? '1 entry' : agentGroup.items.length + ' entries'));
      agentWrap.append(agentHead);
      for (const item of agentGroup.items) {
        const pendingAction = actingProposals.get(item.id) || null;
        const busy = Boolean(pendingAction);
        const labelRef = qualify ? item.project + item.item : item.item;
        const card = el('article', 'proposal-card' + (actionable ? '' : ' readonly') + (busy ? ' pending' : ''));
        card.dataset.proposalId = item.id;
        const meta = el('div', 'proposal-meta');
        const left = el('div', 'proposal-meta-left');
        left.append(el('span', 'badge', item.type_title || label(item.type)), el('span', 'item-ref', item.item));
        left.append(el('span', '', item.project_title + ' / ' + (item.niche ? label(item.niche) : 'Project-wide')));
        const prov = provenanceText(item);
        if (prov) left.append(el('span', '', prov));
        meta.append(left, el('time', 'card-date', date(item.saved_at)));
        card.append(meta, el('div', 'proposal-text', item.summary));
        if (item.replaces) {
          const rep = el('div', 'proposal-replaces');
          rep.append(el('span', '', 'Replaces ' + item.replaces.item + ': ' + item.replaces.summary));
          const openTarget = el('button', 'text-button', 'Open ' + item.replaces.item);
          openTarget.onclick = () => openFromProposals(item.project, item.replaces.item);
          rep.append(openTarget);
          card.append(rep);
        }
        if (item.body) {
          const bodyLabel = item.kind === 'rule' ? 'Why: ' : 'Details: ';
          card.append(el('div', 'proposal-why', bodyLabel + item.body));
        }
        const actions = el('div', 'proposal-actions');
        if (actionable) {
          const idx = flatIds.indexOf(item.id);
          const nextId = idx >= 0 ? (flatIds[idx + 1] || flatIds[idx - 1] || null) : null;
          const confirm = el('button', 'primary', pendingAction === 'active' ? 'Saving…' : 'Put in force');
          confirm.dataset.proposalAction = 'confirm'; confirm.disabled = busy;
          confirm.setAttribute('aria-label', 'Put ' + labelRef + ' in force');
          confirm.onclick = () => actOnProposal(item, 'active', nextId);
          const decline = el('button', 'secondary', pendingAction === 'retired' ? 'Declining…' : 'Decline');
          decline.dataset.proposalAction = 'decline'; decline.disabled = busy;
          decline.setAttribute('aria-label', 'Decline ' + labelRef);
          decline.onclick = () => actOnProposal(item, 'retired', nextId);
          actions.append(confirm, decline);
        }
        const open = el('button', 'text-button', 'Open in library');
        open.setAttribute('aria-label', 'Open ' + labelRef + ' in library');
        open.onclick = () => openFromProposals(item.project, item.item);
        actions.append(open);
        card.append(actions);
        agentWrap.append(card);
      }
      deptWrap.append(agentWrap);
    }
    frag.append(deptWrap);
  }
  return frag;
}
function renderProposals(digest, focusTarget = null) {
  const root = $('proposals-content');
  const activeId = root.contains(document.activeElement) ? document.activeElement.id : '';
  root.replaceChildren();
  const summary = el('div', 'proposals-summary'); summary.id = 'proposals-summary'; summary.tabIndex = -1;
  const winText = digest.since === 'all' ? 'open' : windowPhrase(digest.since);
  const noun = digest.total_proposed === 1 ? 'proposed rule' : 'proposed rules';
  summary.append(el('strong', '', `${digest.total_proposed} ${noun}`), el('span', '', winText));
  if (digest.older_proposed > 0) {
    summary.append(el('span', '', '· ' + digest.older_proposed + ' older waiting'));
    const showAll = el('button', 'text-button', 'Show all open');
    showAll.onclick = () => {state.proposalsSince = 'all'; $('proposals-window').value = 'all'; loadProposals(false, {summary: true});};
    summary.append(showAll);
  }
  root.append(summary);

  const propSection = el('section', 'proposal-section');
  const propHead = el('div', 'proposal-section-head');
  propHead.append(el('h2', '', 'Proposed rules'), el('span', 'badge', String(digest.total_proposed)));
  const flatIds = digest.groups.flatMap(g => g.agents.flatMap(a => a.items.map(i => i.id)));
  if (digest.proposed_truncated) propHead.append(el('span', 'subtle', `Showing newest ${flatIds.length} of ${digest.total_proposed} · filter by project to narrow`));
  propSection.append(propHead);
  if (digest.groups.length) {
    propSection.append(renderProposalGroups(digest.groups, {actionable: true, flatIds}));
  } else {
    const empty = el('div', 'empty-state');
    empty.append(el('h3', '', digest.older_proposed > 0 ? 'No proposed rules in this window.' : 'All caught up.'),
      el('p', '', digest.older_proposed > 0
        ? `${digest.older_proposed} older proposed ${digest.older_proposed === 1 ? 'rule is' : 'rules are'} still open outside this window.`
        : 'Rules inferred by your agents appear here. Nothing blocks on review.'));
    if (digest.older_proposed > 0) {
      const btn = el('button', 'secondary', 'Show all open proposals');
      btn.onclick = () => {state.proposalsSince = 'all'; $('proposals-window').value = 'all'; loadProposals(false, {summary: true});};
      empty.append(btn);
    }
    propSection.append(empty);
  }
  root.append(propSection);

  const actLabel = windowLabel(digest.activity_since);
  const actPhrase = windowPhrase(digest.activity_since);
  const decSection = el('section', 'proposal-section');
  const decHead = el('div', 'proposal-section-head');
  decHead.append(el('h2', '', 'New decisions'), el('span', 'badge', String(digest.decisions_total)),
    el('span', 'readonly-badge', 'Read-only · ' + actLabel));
  if (digest.decisions_truncated) decHead.append(el('span', 'subtle', `Showing newest ${digest.decisions.length} of ${digest.decisions_total}`));
  decSection.append(decHead);
  if (digest.decisions.length) decSection.append(renderProposalGroups(groupDigestItems(digest.decisions), {actionable: false}));
  else decSection.append(el('p', 'subtle', 'No new decisions ' + actPhrase + '.'));
  root.append(decSection);

  const deSection = el('section', 'proposal-section');
  const deHead = el('div', 'proposal-section-head');
  deHead.append(el('h2', '', 'New dead ends'), el('span', 'badge', String(digest.dead_ends_total)),
    el('span', 'readonly-badge', 'Read-only · ' + actLabel));
  if (digest.dead_ends_truncated) deHead.append(el('span', 'subtle', `Showing newest ${digest.dead_ends.length} of ${digest.dead_ends_total}`));
  deSection.append(deHead);
  if (digest.dead_ends.length) deSection.append(renderProposalGroups(groupDigestItems(digest.dead_ends), {actionable: false}));
  else deSection.append(el('p', 'subtle', 'No new dead ends ' + actPhrase + '.'));
  root.append(deSection);

  if (focusTarget?.proposalId) {
    const btn = root.querySelector(`[data-proposal-id="${CSS.escape(focusTarget.proposalId)}"] [data-proposal-action="confirm"]:not(:disabled)`);
    if (btn) btn.focus({preventScroll: true});
    else summary.focus({preventScroll: true});
  } else if (focusTarget?.summary) {
    summary.focus({preventScroll: true});
  } else if (activeId && $(activeId)) {
    $(activeId).focus({preventScroll: true});
  }
}
function stopAgentsRequest() {
  agentsController?.abort(); state.agentsRequest++;
  $('agents')?.setAttribute('aria-busy', 'false');
}
function clearCreatedAgentKey() {
  state.createdAgentKey = null;
  const box = $('agent-key-reveal');
  if (box) {box.hidden = true; box.replaceChildren();}
}
async function copyText(text, button, defaultLabel) {
  let ok = false;
  try {
    if (navigator.clipboard?.writeText) {await navigator.clipboard.writeText(text); ok = true;}
  } catch {}
  if (!ok) {
    const prev = document.activeElement;
    const area = document.createElement('textarea');
    area.value = text; area.setAttribute('readonly', '');
    area.style.position = 'fixed'; area.style.top = '0'; area.style.left = '0'; area.style.opacity = '0';
    document.body.append(area); area.select(); area.setSelectionRange(0, text.length);
    try {ok = document.execCommand('copy');} catch {ok = false;}
    area.remove();
    const restore = (prev && prev !== document.body && prev.isConnected) ? prev : button;
    restore?.focus({preventScroll: true});
  }
  if (!ok) {showNotice('Copy was blocked by the browser. Select the text and copy it manually.', true); return;}
  if (button._origAria === undefined) button._origAria = button.getAttribute('aria-label');
  button.textContent = 'Copied';
  if (button._origAria) button.setAttribute('aria-label', 'Copied');
  clearTimeout(button._copyTimer);
  button._copyTimer = setTimeout(() => {
    button.textContent = defaultLabel;
    if (button._origAria) button.setAttribute('aria-label', button._origAria);
  }, 1800);
}
function agentSnippets(created, meta) {
  const app = meta.app || APP_NAME;
  const baseUrl = meta.base_url || window.location.origin;
  const endpoint = meta.endpoint || baseUrl + '/mcp';
  const key = created.key;
  const envVar = app.toUpperCase() + '_API_KEY';
  const claudeJson = JSON.stringify({
    mcpServers: {
      [app]: {
        type: 'http',
        url: endpoint,
        headers: {Authorization: 'Bearer ' + key}
      }
    }
  }, null, 2);
  const claudeCli = `claude mcp add --transport http ${app} ${endpoint} --header "Authorization: Bearer ${key}"`;
  const codexEnv = `export ${envVar}="${key}"`;
  const codexPs = `$env:${envVar}="${key}"`;
  const codexToml = `[mcp_servers.${app}]\nurl = "${endpoint}"\nbearer_token_env_var = "${envVar}"`;
  const codexCli = `codex mcp add ${app} --url ${endpoint} --bearer-token-env-var ${envVar}`;
  const payload = created.default_project ? '{}' : '{"project": "<project>"}';
  const curlCmd = `curl -sS ${baseUrl}/v1/context -H "Authorization: Bearer ${key}" -H "Content-Type: application/json" -d '${payload}'`;
  const scopeParts = [];
  if (created.default_project) scopeParts.push(`Default project "${created.default_project}" is pinned: omit project on HTTP /v1/* or pass project="" on hosted MCP tools.`);
  else scopeParts.push('No default project pinned: pass project on each call.');
  if (created.default_niche) scopeParts.push(`Default department "${created.default_niche}" scopes context() and remember() (pass niche="/" for project-wide).`);
  const scopeNote = scopeParts.join(' ');
  return [
    {
      id: 'claude-code', label: 'Claude Code', note: scopeNote,
      blocks: [
        {title: 'Option 1: CLI command', code: claudeCli},
        {title: 'Option 2: ~/.claude.json or .mcp.json', code: claudeJson}
      ]
    },
    {
      id: 'codex', label: 'Codex', note: 'Codex reads the token from an environment variable named by bearer_token_env_var. ' + scopeNote,
      blocks: [
        {title: '1a. Export key (bash / zsh)', code: codexEnv},
        {title: '1b. Export key (PowerShell)', code: codexPs},
        {title: '2. ~/.codex/config.toml', code: codexToml},
        {title: 'Or register via CLI', code: codexCli}
      ]
    },
    {
      id: 'sdk', label: 'HTTP / SDK', note: scopeNote,
      blocks: [
        {title: 'HTTP /v1/context (curl)', code: curlCmd},
        {title: 'MCP Streamable HTTP endpoint', code: endpoint},
        {title: 'Authorization header', code: 'Authorization: Bearer ' + key}
      ]
    }
  ];
}
function renderSnippetPanel(panel, tab) {
  panel.replaceChildren();
  if (tab.note) panel.append(el('p', 'snippet-note', tab.note));
  for (const block of tab.blocks) {
    const box = el('div', 'snippet-box');
    const bar = el('div', 'snippet-bar');
    const copyBtn = el('button', 'secondary', 'Copy');
    copyBtn.type = 'button';
    copyBtn.setAttribute('aria-label', 'Copy ' + block.title);
    copyBtn.onclick = () => copyText(block.code, copyBtn, 'Copy');
    bar.append(el('span', '', block.title), copyBtn);
    box.append(bar, el('pre', '', block.code));
    panel.append(box);
  }
}
function renderAgentReveal(focusReveal = false) {
  const box = $('agent-key-reveal');
  const created = state.createdAgentKey;
  if (!created) {box.hidden = true; box.replaceChildren(); return;}
  box.hidden = false;
  box.setAttribute('role', 'region');
  box.setAttribute('aria-labelledby', 'agent-reveal-title');
  const snippets = agentSnippets(created, state.agentsMeta);
  if (!snippets.some(s => s.id === state.snippetTab)) state.snippetTab = snippets[0].id;
  const active = snippets.find(s => s.id === state.snippetTab) || snippets[0];

  const head = el('div', 'agent-reveal-head');
  const titleWrap = el('div');
  const heading = el('h2', '', 'Key created for ' + created.agent); heading.id = 'agent-reveal-title';
  titleWrap.append(heading, el('p', 'agent-reveal-warn', 'Copy this key now. For your security, it will never be shown again.'));
  const dismiss = el('button', 'secondary', 'I\u2019ve saved this key');
  dismiss.onclick = () => {clearCreatedAgentKey(); $('new-agent-key')?.focus({preventScroll: true});};
  head.append(titleWrap, dismiss);

  const secretRow = el('div', 'agent-secret-row');
  const code = el('code', 'agent-secret-code', created.key);
  const copyKey = el('button', 'primary', 'Copy key');
  copyKey.onclick = () => copyText(created.key, copyKey, 'Copy key');
  secretRow.append(code, copyKey);

  const tabs = el('div', 'snippet-tabs');
  tabs.setAttribute('role', 'tablist'); tabs.setAttribute('aria-label', 'Agent client configuration');
  const panel = el('div', 'snippet-stack');
  panel.id = 'agent-snippet-panel';
  panel.setAttribute('role', 'tabpanel');
  panel.setAttribute('aria-labelledby', 'snippet-tab-' + active.id);
  renderSnippetPanel(panel, active);

  const tabButtons = [];
  const selectTab = (index, moveFocus = false) => {
    const s = snippets[index];
    state.snippetTab = s.id;
    tabButtons.forEach((other, i) => {
      const sel = i === index;
      other.classList.toggle('selected', sel);
      other.setAttribute('aria-selected', String(sel));
      other.tabIndex = sel ? 0 : -1;
    });
    panel.setAttribute('aria-labelledby', 'snippet-tab-' + s.id);
    renderSnippetPanel(panel, s);
    if (moveFocus) tabButtons[index].focus({preventScroll: true});
  };
  snippets.forEach((s, index) => {
    const selected = s.id === active.id;
    const btn = el('button', 'snippet-tab' + (selected ? ' selected' : ''), s.label);
    btn.id = 'snippet-tab-' + s.id;
    btn.type = 'button'; btn.setAttribute('role', 'tab');
    btn.setAttribute('aria-selected', String(selected));
    btn.setAttribute('aria-controls', panel.id);
    btn.tabIndex = selected ? 0 : -1;
    btn.onclick = () => selectTab(index, false);
    btn.onkeydown = event => {
      const last = snippets.length - 1;
      if (event.key === 'ArrowRight') {event.preventDefault(); selectTab((index + 1) % snippets.length, true);}
      else if (event.key === 'ArrowLeft') {event.preventDefault(); selectTab((index + last) % snippets.length, true);}
      else if (event.key === 'Home') {event.preventDefault(); selectTab(0, true);}
      else if (event.key === 'End') {event.preventDefault(); selectTab(last, true);}
    };
    tabButtons.push(btn); tabs.append(btn);
  });

  box.replaceChildren(head, secretRow, tabs, panel);
  if (focusReveal) copyKey.focus({preventScroll: true});
}
async function loadAgents(force = false) {
  const version = ++state.agentsRequest;
  agentsController?.abort(); const controller = agentsController = new AbortController();
  if (!force && cache.agents) renderAgents(cache.agents);
  else if (!cache.agents) {
    $('agents-list').replaceChildren(el('p', 'pending-label', 'Loading agent keys…'));
    for (let i = 0; i < 3; i++) {const row = el('div', 'skeleton-card'); row.append(el('div', 'skeleton-line long')); row.setAttribute('aria-hidden', 'true'); $('agents-list').append(row);}
  }
  $('agents').setAttribute('aria-busy', 'true');
  try {
    const data = await api('agent-keys', {signal: controller.signal});
    if (state.view !== 'agents' || version !== state.agentsRequest) return;
    const prevBase = state.agentsMeta.base_url || window.location.origin;
    const prevEndpoint = state.agentsMeta.endpoint || (prevBase + '/mcp');
    state.agentsMeta = {endpoint: data.endpoint, base_url: data.base_url, app: data.app};
    cache.agents = data.keys || [];
    // Only refresh the reveal panel if its rendered URL actually changed; never clobber focus/selection.
    if (state.createdAgentKey && (prevEndpoint !== data.endpoint || prevBase !== data.base_url)) renderAgentReveal(false);
    renderAgents(cache.agents);
  } catch (error) {
    if (state.view !== 'agents' || version !== state.agentsRequest || error.name === 'AbortError') return;
    if (error.status !== 401) showNotice('Could not load agent keys. ' + error.message, true);
    if (!cache.agents) {
      const empty = el('div', 'empty-state');
      empty.append(el('h2', '', 'Could not load agent keys.'), el('p', '', error.message));
      const retry = el('button', 'secondary', 'Try again'); retry.onclick = () => loadAgents(true);
      empty.append(retry); $('agents-list').replaceChildren(empty);
    }
  } finally {if (version === state.agentsRequest) $('agents').setAttribute('aria-busy', 'false');}
}
function projectTitle(slug) {
  if (!slug) return null;
  const found = state.projects.find(p => p.slug === slug);
  return found ? (found.title || label(found.slug)) : label(slug);
}
function agentCard(item, nextActiveId = null) {
  const revoked = Boolean(item.revoked_at);
  const busy = revokingKeys.has(item.id);
  const card = el('article', 'agent-card' + (revoked ? ' revoked' : '') + (busy ? ' pending' : ''));
  card.dataset.agentKeyId = item.id;
  const copy = el('div', 'agent-card-copy');
  const top = el('div', 'agent-card-top');
  top.append(
    el('span', 'agent-chip', item.agent),
    el('span', 'badge' + (revoked ? ' archived' : ' active-key'), revoked ? 'Revoked' : 'Active'),
    el('code', 'agent-prefix', item.key_prefix)
  );
  const defaults = [
    item.default_project ? 'Project: ' + projectTitle(item.default_project) : 'Any project',
    item.default_niche ? 'Department: ' + item.default_niche : 'Project-wide'
  ].join(' · ');
  const times = [
    'Created ' + date(item.created_at),
    item.last_seen_at ? 'Last seen ' + fullDate(item.last_seen_at) : 'Never used',
    revoked ? 'Revoked ' + fullDate(item.revoked_at) : null
  ].filter(Boolean).join(' · ');
  copy.append(top, el('p', 'agent-card-meta', defaults), el('p', 'agent-card-meta', times));
  card.append(copy);
  if (!revoked) {
    const btn = el('button', 'secondary', busy ? 'Revoking…' : 'Revoke key');
    btn.disabled = busy;
    btn.dataset.revokeKey = item.id;
    btn.setAttribute('aria-label', 'Revoke key ' + item.key_prefix + ' for ' + item.agent);
    btn.onclick = async () => {
      if (!await confirmAction(
        'Revoke key for ' + item.agent + '?',
        'Requests using ' + item.key_prefix + ' will be rejected immediately with 401. Existing memories stay intact.',
        'Revoke key'
      )) return;
      // Abort any in-flight GET so a stale response can never resurrect this key as Active.
      stopAgentsRequest();
      revokingKeys.add(item.id);
      renderAgents(cache.agents || []);
      let succeeded = false;
      try {
        const updated = await api('agent-keys/' + encodeURIComponent(item.id), {method: 'DELETE'});
        succeeded = true;
        if (state.createdAgentKey?.id === item.id) clearCreatedAgentKey();
        cache.agents = (cache.agents || []).map(k => k.id === item.id ? {...k, revoked_at: updated.revoked_at || new Date().toISOString()} : k);
        state.usage = {...state.usage, agent_keys: Math.max(0, (state.usage.agent_keys || 0) - 1)};
        renderUsage(state.usage); renderOnboarding();
        showNotice('Key ' + item.key_prefix + ' for ' + item.agent + ' revoked. Access ended immediately.');
      } catch (error) {
        if (error.status !== 401) showNotice('Could not revoke key. ' + error.message, true);
      } finally {
        revokingKeys.delete(item.id);
        if (state.view === 'agents') {
          renderAgents(cache.agents || [], succeeded ? {nextKeyId: nextActiveId} : {keyId: item.id});
        }
      }
    };
    card.append(btn);
  }
  return card;
}
function renderAgents(keys, focusTarget = null) {
  const root = $('agents-list');
  const revokedWasOpen = Boolean(root.querySelector('.agent-revoked-details')?.open);
  const active = keys.filter(k => !k.revoked_at);
  const revoked = keys.filter(k => k.revoked_at);
  root.replaceChildren();
  if (!active.length && !revoked.length) {
    const empty = el('div', 'empty-state');
    empty.append(
      el('h2', '', 'No hosted agent keys yet.'),
      el('p', '', 'Create a key for each agent in your fleet to stamp its handle automatically and pin its default project or department.')
    );
    const btn = el('button', 'primary', 'New agent key');
    btn.onclick = openAgentKeyDialog;
    empty.append(btn);
    root.append(empty);
    if (focusTarget) $('new-agent-key')?.focus({preventScroll: true});
    return;
  }
  if (!active.length) {
    const empty = el('div', 'empty-state');
    empty.append(el('h2', '', 'No active agent keys.'), el('p', '', 'Create a new key when you are ready to connect an agent.'));
    root.append(empty);
  } else {
    active.forEach((item, idx) => {
      const nextId = active[idx + 1]?.id || active[idx - 1]?.id || null;
      root.append(agentCard(item, nextId));
    });
  }
  if (revoked.length) {
    const details = el('details', 'agent-revoked-details');
    details.open = revokedWasOpen;
    details.append(el('summary', '', `Revoked keys (${revoked.length})`));
    for (const item of revoked) details.append(agentCard(item));
    root.append(details);
  }
  if (focusTarget?.nextKeyId) {
    const nextBtn = root.querySelector(`[data-revoke-key="${CSS.escape(focusTarget.nextKeyId)}"]:not(:disabled)`)
      || root.querySelector('[data-revoke-key]:not(:disabled)');
    (nextBtn || $('new-agent-key'))?.focus({preventScroll: true});
  } else if (focusTarget?.keyId) {
    const sameBtn = root.querySelector(`[data-revoke-key="${CSS.escape(focusTarget.keyId)}"]:not(:disabled)`);
    (sameBtn || $('new-agent-key'))?.focus({preventScroll: true});
  } else if (focusTarget) {
    $('new-agent-key')?.focus({preventScroll: true});
  }
}
async function syncAgentKeyNiches() {
  const version = ++state.agentNicheRequest;
  const proj = $('agent-key-project').value;
  const nicheInput = $('agent-key-niche');
  const note = $('agent-key-niche-note');
  const datalist = $('agent-key-niches');
  datalist.replaceChildren();
  if (proj === 'global') {
    nicheInput.value = ''; nicheInput.disabled = true;
    note.textContent = 'The global project does not use departments.';
    return;
  }
  nicheInput.disabled = false;
  note.textContent = 'Scopes context() and remember() on the project by default. Auto-created on first write; pass niche="/" to override.';
  if (!proj) return;
  try {
    const tax = cache.taxonomy.get(proj) || await api('taxonomy/' + encodeURIComponent(proj));
    putCache(cache.taxonomy, proj, tax);
    if (version !== state.agentNicheRequest || $('agent-key-project').value !== proj) return;
    datalist.replaceChildren();
    for (const n of tax.niches || []) datalist.append(new Option(n.title || label(n.slug), n.slug));
  } catch {}
}
function openAgentKeyDialog() {
  if (state.creatingAgentKey || $('agent-key-dialog').open) return;
  $('agent-key-handle').value = '';
  $('agent-key-niche').value = '';
  $('agent-key-error').textContent = '';
  setOptions($('agent-key-project'), state.projects, 'None (agent specifies project)');
  $('agent-key-project').value = '';
  syncAgentKeyNiches();
  $('agent-key-dialog').showModal();
  $('agent-key-handle').focus();
}
function closeAgentKeyDialog() {
  if (state.creatingAgentKey) return;
  if (($('agent-key-handle').value.trim() || $('agent-key-niche').value.trim()) && !window.confirm('Discard this unfinished agent key?')) return;
  $('agent-key-dialog').close();
}
async function loadConnections() {
  const version = ++state.connectionsRequest;
  if (cache.connections) renderConnections(cache.connections);
  else {
    $('connections').replaceChildren(el('p', 'pending-label', 'Loading connections…'));
    for (let i = 0; i < 3; i++) {const row = el('div', 'skeleton-card'); row.append(el('div', 'skeleton-line long')); row.setAttribute('aria-hidden', 'true'); $('connections').append(row);}
  }
  $('connections').setAttribute('aria-busy', 'true');
  try {
    const rows = await api('connections');
    if (state.view !== 'connections' || version !== state.connectionsRequest) return;
    cache.connections = rows; renderConnections(rows);
  } catch (error) {
    if (state.view === 'connections' && version === state.connectionsRequest && error.status !== 401) {
      showNotice(error.message, true);
      if (!cache.connections) {
        const wrap = el('div', 'empty-state');
        wrap.append(el('h2', '', 'Could not load connections.'), el('p', '', error.message));
        const btn = el('button', 'secondary', 'Try again');
        btn.onclick = () => loadConnections();
        wrap.append(btn);
        $('connections').replaceChildren(wrap);
      }
    }
  }
  finally {if (version === state.connectionsRequest) $('connections').setAttribute('aria-busy', 'false');}
}
function renderConnections(rows) {
    rows = rows.filter(row => !revoking.has(row.client_id));
    $('connections').replaceChildren(el('p', 'connections-note', 'These are saved OAuth approvals for your account, not live online sessions. Older connections and shared API keys are not listed. Reconnect an older agent once to register it here. Revoking stops renewal; current access can last up to 8 hours.'));
    if (revoking.size) {const status = el('p', 'pending-label', 'Revoking connection…'); status.setAttribute('role', 'status'); $('connections').append(status);}
    if (!rows.length && !revoking.size) {const empty = el('div', 'empty-state'); empty.append(el('h2', '', 'No saved connections yet.'), el('p', '', 'Sign in from your agent’s MCP settings with this account. New OAuth approvals will appear here and survive server restarts.')); $('connections').append(empty);}
    for (const connection of rows) {
      const card = el('article', 'connection-card'); const text = el('div');
      text.append(el('h3', '', connection.name), el('span', 'badge', connection.renewable ? 'Can renew automatically' : 'Approval saved'), el('p', '', 'Approved ' + date(connection.created_at)));
      if (connection.renewal_expires_at) text.append(el('p', '', 'Renewal credential expires ' + date(connection.renewal_expires_at)));
      const revoke = el('button', 'secondary', 'Revoke connection'); revoke.onclick = async () => {
        if (!await confirmAction('Revoke this connection?', 'This agent will need your approval to reconnect after its current access token expires.', 'Revoke connection')) return;
        revoking.add(connection.client_id); renderConnections(cache.connections || rows);
        try {
          await api('connections/' + encodeURIComponent(connection.client_id), {method: 'DELETE'});
          cache.connections = (cache.connections || rows).filter(row => row.client_id !== connection.client_id);
          showNotice('Connection revoked. Automatic renewal is disabled.');
        } catch (error) {if (error.status !== 401) showNotice('Revocation failed. The connection has been restored. ' + error.message, true);}
        finally {revoking.delete(connection.client_id); if (state.view === 'connections') renderConnections(cache.connections || rows);}
      };
      card.append(text, revoke); $('connections').append(card);
    }
}
for (const view of ['active', 'proposals', 'board', 'archived', 'agents', 'connections']) $('nav-' + view).onclick = () => {
  if (view === 'proposals') {openProposalsView(''); return;}
  if (view === 'board') {openBoardView(''); return;}
  stopLibraryRequests(); stopProposalsRequest(); stopBoardRequest(); stopAgentsRequest();
  state.connectionsRequest++; clearTimeout(searchTimer);
  if (view !== 'agents') clearCreatedAgentKey();
  state.view = view; state.project = ''; state.offset = 0; state.taxonomyRequest++; clearReader();
  renderHeading();
  if (view === 'agents') loadAgents();
  else if (view === 'connections') loadConnections();
  else chooseProject('');
};
$('board-project').onchange = () => {state.boardProject = $('board-project').value; loadBoard();};
$('board-stage').onchange = () => {state.boardStage = $('board-stage').value; loadBoard(false, null, {keepHandoffs: true});};
$('board-refresh').onclick = async () => {
  $('board-refresh').disabled = true; $('board-refresh').setAttribute('aria-busy', 'true');
  try {await Promise.all([reloadProjects(), loadBoard(true)]);}
  catch (error) {if (error.status !== 401) showNotice('Could not refresh board. ' + error.message, true);}
  finally {$('board-refresh').disabled = false; $('board-refresh').setAttribute('aria-busy', 'false');}
};
$('new-agent-key').onclick = openAgentKeyDialog;
$('agents-refresh').onclick = async () => {
  $('agents-refresh').disabled = true; $('agents-refresh').setAttribute('aria-busy', 'true');
  try {await Promise.all([reloadProjects(), loadAgents(true)]);}
  catch (error) {if (error.status !== 401) showNotice('Could not refresh agent keys. ' + error.message, true);}
  finally {$('agents-refresh').disabled = false; $('agents-refresh').setAttribute('aria-busy', 'false');}
};
$('agent-key-project').onchange = syncAgentKeyNiches;
$('close-agent-key').onclick = closeAgentKeyDialog;
$('cancel-agent-key').onclick = closeAgentKeyDialog;
$('agent-key-dialog').addEventListener('cancel', event => {event.preventDefault(); closeAgentKeyDialog();});
$('agent-key-form').onsubmit = async event => {
  event.preventDefault();
  if (state.creatingAgentKey) return;
  state.creatingAgentKey = true;
  $('save-agent-key').disabled = true; $('save-agent-key').textContent = 'Creating…';
  $('agent-key-error').textContent = '';
  try {
    const created = await api('agent-keys', {
      method: 'POST',
      body: JSON.stringify({
        agent: $('agent-key-handle').value,
        default_project: $('agent-key-project').value || null,
        default_niche: $('agent-key-niche').disabled ? null : ($('agent-key-niche').value.trim() || null)
      })
    });
    // Abort any older in-flight GET only after POST succeeds so a failed POST never strands
    // an initial skeleton load, and a stale GET can never overwrite the newly created key.
    stopAgentsRequest();
    const hadList = Array.isArray(cache.agents);
    $('agent-key-dialog').close();
    state.createdAgentKey = created;
    state.snippetTab = 'claude-code';
    const {key: _omit, ...listed} = created;
    cache.agents = [listed, ...(cache.agents || [])];
    state.usage = {...state.usage, agent_keys: (state.usage.agent_keys || 0) + 1};
    renderUsage(state.usage); renderOnboarding();
    renderAgentReveal(true);
    renderAgents(cache.agents);
    showNotice('Agent key created for ' + created.agent + '. Copy it now; it will not be shown again.');
    if (!hadList) loadAgents(true);
  } catch (error) {
    $('agent-key-error').textContent = error.message;
  } finally {
    state.creatingAgentKey = false;
    $('save-agent-key').disabled = false; $('save-agent-key').textContent = 'Create key';
  }
};
$('open-proposals').onclick = () => openProposalsView('');
$('proposals-project').onchange = () => {state.proposalsProject = $('proposals-project').value; loadProposals();};
$('proposals-window').onchange = () => {state.proposalsSince = $('proposals-window').value; loadProposals();};
$('proposals-refresh').onclick = async () => {
  $('proposals-refresh').disabled = true; $('proposals-refresh').setAttribute('aria-busy', 'true');
  cache.proposals.clear();
  try {await Promise.all([reloadProjects(), loadProposals(true)]);}
  catch (error) {if (error.status !== 401) showNotice('Could not refresh proposals. ' + error.message, true);}
  finally {$('proposals-refresh').disabled = false; $('proposals-refresh').setAttribute('aria-busy', 'false');}
};
let searchTimer;
$('search').oninput = () => {clearTimeout(searchTimer); searchTimer = setTimeout(() => {state.offset = 0; clearReader(); loadMemories();}, 250);};
for (const id of ['type-filter', 'niche-filter']) $(id).onchange = () => {state.offset = 0; clearReader(); loadMemories();};
$('status-filter').onchange = () => {state.status = $('status-filter').value; state.offset = 0; clearReader(); loadMemories();};
$('sort-order').onchange = () => {state.sort = $('sort-order').value; state.offset = 0; clearReader(); loadMemories();};
async function changePage(direction) {
  state.offset = Math.max(0, state.offset + direction * PAGE_SIZE);
  clearReader(); await loadMemories();
  $('memory-list').scrollTop = 0;
  if (window.innerWidth <= 900) document.querySelector('.results-heading').scrollIntoView({block: 'start'});
}
$('previous').onclick = () => changePage(-1);
$('next').onclick = () => changePage(1);
$('refresh').onclick = async () => {
  $('refresh').disabled = true; $('refresh').setAttribute('aria-busy', 'true');
  cache.proposals.clear(); state.proposalsData = null;
  try {
    await Promise.all([loadMemories(), reloadProjects().then(async () => {
      const version = state.taxonomyRequest, project = state.project;
      const projects = project ? [project] : state.projects.map(row => row.slug);
      const rows = await fetchTaxonomyMap(projects, true);
      if (version !== state.taxonomyRequest || state.view === 'connections') return;
      applyFilterTaxonomy(rows);
    })]);
  } catch(error) {if (error.status !== 401) showNotice(error.message, true);}
  finally {$('refresh').disabled = false; $('refresh').setAttribute('aria-busy', 'false');}
};
$('new-memory').onclick = () => openEditor();
$('edit-project').onchange = () => editorTaxonomy($('edit-project').value);
$('edit-type').onchange = showKindFields;
$('edit-content').oninput = updateCharCount;
$('close-editor').onclick = closeEditor; $('cancel-edit').onclick = closeEditor;
$('editor').addEventListener('cancel', event => {event.preventDefault(); closeEditor();});
function openOrganizer(kind) {
  if (state.saving || state.organizing) {showNotice('Finishing the current save…'); return;}
  if (kind !== 'project' && !$('edit-project').value) {
    if ($('editor').open) $('editor-error').textContent = 'Choose a project first.';
    else showNotice('Choose a project first.', true);
    return;
  }
  state.organizeKind = kind;
  const noun = kind === 'niche' ? 'category' : kind;
  $('organize-title').textContent = 'New ' + noun;
  $('save-organize').textContent = 'Create ' + noun;
  $('organize-name').value = ''; $('organize-description').value = '';
  $('organize-holds').value = 'note'; $('organize-preset').value = 'default';
  $('organize-error').textContent = '';
  $('project-description').hidden = kind !== 'project'; $('type-settings').hidden = kind !== 'type';
  $('organize').showModal(); $('organize-name').focus();
}
function closeOrganizer() {
  if (state.organizing) return;
  if (($('organize-name').value || $('organize-description').value) && !window.confirm('Discard this unfinished ' + (state.organizeKind === 'niche' ? 'category' : state.organizeKind) + '?')) return;
  $('organize').close();
}
$('add-project').onclick = () => openOrganizer('project');
$('add-type').onclick = () => openOrganizer('type'); $('add-niche').onclick = () => openOrganizer('niche');
$('close-organize').onclick = closeOrganizer; $('cancel-organize').onclick = closeOrganizer;
$('organize').addEventListener('cancel', event => {event.preventDefault(); closeOrganizer();});
$('organize-form').onsubmit = async event => {
  event.preventDefault();
  if (state.organizing) return;
  state.organizing = true; $('save-organize').disabled = true; $('organize-error').textContent = '';
  try {
    const kind = state.organizeKind;
    const result = await api(kind === 'project' ? 'projects' : 'taxonomy/' + encodeURIComponent($('edit-project').value), {
      method: 'POST', body: JSON.stringify(kind === 'project' ? {title: $('organize-name').value, description: $('organize-description').value, preset: $('organize-preset').value} :
        {name: $('organize-name').value, kind, holds: $('organize-holds').value})
    });
    $('organize').close();
    if (kind === 'project') {
      state.projects.push({...result, memories: 0});
      syncProposalsProjectOptions();
      cache.taxonomy.delete(result.slug);
      const navigation = chooseProject(result.slug);
      showNotice('Project created. Its types are ready for your first memories.');
      await Promise.all([reloadProjects(), navigation]);
    }
    else {
      const projSlug = $('edit-project').value;
      const oldType = $('edit-type').value, oldNiche = $('edit-niche').value;
      cache.taxonomy.delete(projSlug);
      await editorTaxonomy(projSlug);
      $('edit-type').value = kind === 'type' ? result.slug : oldType;
      $('edit-niche').value = kind === 'niche' ? result.slug : oldNiche;
      showKindFields();
      if ((state.view === 'active' || state.view === 'archived') && (!state.project || state.project === projSlug)) {
        const projects = state.project ? [state.project] : state.projects.map(row => row.slug);
        try { applyFilterTaxonomy(await fetchTaxonomyMap(projects, false)); } catch {}
      }
    }
  } catch (error) {$('organize-error').textContent = error.message;}
  finally {state.organizing = false; $('save-organize').disabled = false;}
};
function onboardingDismissKey() {
  return 'mayinsa_onboarding_dismissed:' + ($('account-email')?.textContent || 'default');
}
function onboardingDismissed() {
  try {return localStorage.getItem(onboardingDismissKey()) === '1';} catch {return false;}
}
function renderOnboarding() {
  const card = $('onboarding-card');
  if (!card) return;
  const hasProject = state.projects.some(p => p.slug !== 'global');
  const hasMemory = state.projects.reduce((n, p) => n + Number(p.memories || 0), 0) > 0;
  const hasAgent = Number(state.usage?.agent_keys || 0) > 0;
  const hide = state.view !== 'active' || onboardingDismissed() || (hasProject && hasMemory && hasAgent);
  card.hidden = hide;
  const mark = (stepId, btnId, done, doneText, todoText) => {
    $(stepId)?.classList.toggle('done', done);
    const btn = $(btnId);
    if (btn) {btn.disabled = done; btn.textContent = done ? doneText : todoText;}
  };
  mark('ob-step-project', 'ob-create-project', hasProject, 'Done', 'Create project');
  mark('ob-step-memory', 'ob-create-memory', hasMemory, 'Done', 'New memory');
  mark('ob-step-agent', 'ob-create-key', hasAgent, 'Connected', 'Connect agent');
}
function renderUsage(usage) {
  state.usage = usage || state.usage;
  const fmt = (used, cap) => cap > 0 ? `${used} / ${cap}` : `${used} / ∞`;
  if ($('usage-projects')) $('usage-projects').textContent = fmt(state.usage.projects || 0, state.usage.projects_limit || 0);
  if ($('usage-memories')) $('usage-memories').textContent = fmt(state.usage.memories || 0, state.usage.memories_limit || 0);
  if ($('usage-keys')) $('usage-keys').textContent = fmt(state.usage.agent_keys || 0, state.usage.agent_keys_limit || 0);
}
if ($('dismiss-onboarding')) {
  $('dismiss-onboarding').onclick = () => {
    try {localStorage.setItem(onboardingDismissKey(), '1');} catch {}
    renderOnboarding();
  };
}
if ($('ob-create-project')) $('ob-create-project').onclick = () => openOrganizer('project');
if ($('ob-create-memory')) $('ob-create-memory').onclick = () => openEditor();
if ($('ob-create-key')) $('ob-create-key').onclick = () => {$('nav-agents').click(); openAgentKeyDialog();};
async function openAccountDialog() {
  $('account-error').textContent = '';
  $('delete-confirm').value = '';
  $('delete-password').value = '';
  $('acct-email').textContent = $('account-email').textContent || '';
  renderUsage(state.usage);
  $('account-dialog').showModal();
  try {
    const fresh = await api('bootstrap');
    if (fresh.usage) renderUsage(fresh.usage);
  } catch {}
}
function closeAccountDialog() {
  if (state.deletingAccount) return;
  $('account-dialog').close();
}
$('account-settings').onclick = openAccountDialog;
$('close-account').onclick = closeAccountDialog;
$('cancel-account-delete').onclick = closeAccountDialog;
$('account-dialog').addEventListener('cancel', event => {event.preventDefault(); closeAccountDialog();});
$('delete-account-form').onsubmit = async event => {
  event.preventDefault();
  if (state.deletingAccount) return;
  $('account-error').textContent = '';
  if ($('delete-confirm').value.trim() !== 'DELETE') {
    $('account-error').textContent = 'Type DELETE to confirm permanent account deletion.';
    return;
  }
  state.deletingAccount = true; $('delete-account-submit').disabled = true;
  try {
    await api('account/delete', {
      method: 'POST',
      body: JSON.stringify({password: $('delete-password').value, confirm: $('delete-confirm').value.trim()}),
    });
    window.location.assign('/login?notice=deleted');
  } catch (error) {
    $('account-error').textContent = error.message;
  } finally {
    state.deletingAccount = false; $('delete-account-submit').disabled = false;
  }
};
$('logout').onclick = async () => {
  if ($('logout').disabled) return;
  if ($('editor').open && editorSnapshot() !== state.editorOriginal && !window.confirm('Sign out and discard your unsaved changes?')) return;
  $('logout').disabled = true;
  clearCreatedAgentKey();
  try {
    const res = await fetch('/app/api/logout', {
      method: 'POST', credentials: 'same-origin',
      headers: {'X-CSRF-Token': state.csrf, 'Accept': 'application/json'}
    });
    if (res.ok || res.status === 401) {window.location.assign('/login'); return;}
    showNotice('Couldn’t sign out. Please reload and try again.', true);
    $('logout').disabled = false;
  } catch {
    showNotice('Couldn’t sign out. Please try again.', true);
    $('logout').disabled = false;
  }
};
window.addEventListener('beforeunload', event => {if (($('editor').open && editorSnapshot() !== state.editorOriginal) || ($('organize').open && $('organize-name').value) || ($('agent-key-dialog').open && ($('agent-key-handle').value.trim() || $('agent-key-niche').value.trim()))) {event.preventDefault(); event.returnValue = '';}});
document.addEventListener('keydown', event => {
  if (event.key === '/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !$('editor').open && !$('organize').open && !$('agent-key-dialog').open && !$('account-dialog').open && !$('confirm').open && state.view !== 'connections' && state.view !== 'proposals' && state.view !== 'board' && state.view !== 'agents') {event.preventDefault(); $('search').focus();}
});
window.addEventListener('focus', async () => {
  if (!state.unauthorized) return;
  clearCreatedAgentKey();
  try {
    const version = ++state.bootstrapRequest;
    const prevEmail = $('account-email').textContent;
    const data = await api('bootstrap');
    if (version !== state.bootstrapRequest) return;
    const userChanged = Boolean(prevEmail && prevEmail !== data.user.email);
    if (userChanged) {
      for (const id of ['editor', 'organize', 'agent-key-dialog', 'account-dialog', 'confirm']) {
        if ($(id)?.open) $(id).close();
      }
      actingProposals.clear(); revokingKeys.clear(); revoking.clear();
      actingBoard.clear(); actingHandoffs.clear();
      cache.lists.clear(); cache.memories.clear(); cache.taxonomy.clear(); cache.history.clear();
      cache.proposals.clear(); cache.connections = null; cache.agents = null;
      state.project = ''; state.selected = null; state.rawList = null;
      state.proposalsData = null; state.boardData = null; state.handoffsData = null;
    }
    state.csrf = data.csrf; state.unauthorized = false;
    state.projects = data.projects; state.contentLimit = data.content_limit;
    state.proposalsCount = data.proposals || {total: 0, recent: 0};
    state.boardCount = data.board || {active: 0, stale: 0, blocked: 0};
    state.handoffsCount = data.handoffs || {unread: 0};
    renderUsage(data.usage);
    $('account-name').textContent = data.user.name || data.user.email.split('@')[0];
    $('account-email').textContent = data.user.email;
    $('avatar').textContent = (data.user.name || data.user.email).slice(0, 1).toUpperCase();
    syncProposalsProjectOptions();
    renderProjects(); renderProposalsIndicators(); renderBoardIndicator(); renderOnboarding();
    showNotice('Signed in again. You can continue.');
    if (userChanged && state.view === 'connections') await loadConnections();
    else if (userChanged && state.view === 'agents') await loadAgents(true);
    else if (userChanged && state.view === 'proposals') await loadProposals(true);
    else if (userChanged && state.view === 'board') await loadBoard(true);
    else if (userChanged || (!state.rawList && state.view !== 'connections' && state.view !== 'proposals' && state.view !== 'board' && state.view !== 'agents')) await chooseProject(state.project);
    else if (state.view === 'proposals' && !state.proposalsData) await loadProposals(true);
    else if (state.view === 'board') await loadBoard(true, null, {quiet: Boolean(state.boardData)});
    else if (state.view === 'agents' && !cache.agents) await loadAgents(true);
  } catch {}
});
async function init() {
  try {
    const version = ++state.bootstrapRequest;
    const data = await api('bootstrap');
    if (version !== state.bootstrapRequest) return;
    state.csrf = data.csrf; state.projects = data.projects;
    state.contentLimit = data.content_limit;
    state.proposalsCount = data.proposals || {total: 0, recent: 0};
    state.boardCount = data.board || {active: 0, stale: 0, blocked: 0};
    state.handoffsCount = data.handoffs || {unread: 0};
    renderUsage(data.usage);
    $('account-name').textContent = data.user.name || data.user.email.split('@')[0];
    $('account-email').textContent = data.user.email;
    $('avatar').textContent = (data.user.name || data.user.email).slice(0, 1).toUpperCase();
    syncProposalsProjectOptions();
    renderProposalsIndicators(); renderBoardIndicator();
    await chooseProject('');
  } catch (error) {if (error.status !== 401) showNotice(error.message, true); emptyList('Your workspace is unavailable.', 'Please try again in a moment.', () => init());}
}
init();
