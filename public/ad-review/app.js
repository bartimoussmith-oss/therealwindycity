'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const state = { videos: [], current: 0, filter: 'All', query: '' };
  const video = $('player');
  const pad = n => String(n).padStart(3, '0');
  const shortTime = t => t.replace(/\.\d+$/, '');
  const make = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  function show(index, autoplay = false, scroll = false) {
    const item = state.videos[index];
    if (!item) return;
    state.current = index;
    $('player-error').hidden = true;
    video.pause();
    video.poster = item.thumb;
    video.src = item.video;
    video.load();
    $('player-number').textContent = `DRAFT ${pad(item.number)} / 100`;
    $('detail-index').textContent = `DRAFT / ${pad(item.number)}`;
    $('detail-title').textContent = item.title + '.';
    $('detail-body').textContent = item.body.toUpperCase();
    $('detail-date').textContent = item.date.toUpperCase();
    $('detail-time').textContent = `${shortTime(item.start)} – ${shortTime(item.end)}`;
    $('source-link').href = item.meetingUrl;
    $('nav-count').textContent = `${pad(item.number)} / 100`;
    $('prev').disabled = index === 0;
    $('next').disabled = index === state.videos.length - 1;
    const url = new URL(location.href);
    url.searchParams.set('video', item.id);
    history.replaceState(null, '', url);
    document.querySelectorAll('.card').forEach(card => {
      const active = card.dataset.id === item.id;
      card.classList.toggle('is-active', active);
      card.setAttribute('aria-current', active ? 'true' : 'false');
    });
    if (scroll) document.querySelector('.screen-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
    if (autoplay) video.play().catch(() => {});
  }
  function render() {
    const query = state.query.toLowerCase().trim();
    const filtered = state.videos.filter(v => (state.filter === 'All' || v.category === state.filter) &&
      [v.id, v.title, v.category, v.body, v.date, v.excerpt, v.start].join(' ').toLowerCase().includes(query));
    $('results').textContent = `SHOWING ${filtered.length} ${filtered.length === 1 ? 'VIDEO' : 'VIDEOS'}`;
    $('empty').hidden = filtered.length !== 0;
    const fragment = document.createDocumentFragment();
    for (const v of filtered) {
      const card = make('button', 'card' + (v.number - 1 === state.current ? ' is-active' : ''));
      card.type = 'button'; card.dataset.id = v.id;
      card.setAttribute('aria-label', `Play draft ${pad(v.number)}: ${v.title}, ${v.date}`);
      card.setAttribute('aria-current', v.number - 1 === state.current ? 'true' : 'false');
      const photo = make('div', 'card-image');
      const img = document.createElement('img'); img.src = v.thumb; img.alt = ''; img.loading = 'lazy';
      photo.append(img, make('span', 'play-badge', '▶'), make('span', 'card-duration', `0:${String(v.duration).padStart(2, '0')}`));
      const meta = make('div', 'card-label'); meta.append(make('span', '', v.category.toUpperCase()), make('span', '', `NO. ${pad(v.number)}`));
      card.append(photo, meta, make('h3', '', v.title), make('p', '', `${v.date}  /  ${v.body}`));
      fragment.append(card);
    }
    $('grid').replaceChildren(fragment);
  }
  $('grid').addEventListener('click', event => {
    const card = event.target.closest('.card'); if (!card) return;
    const index = state.videos.findIndex(item => item.id === card.dataset.id);
    show(index, true, true);
  });
  document.querySelectorAll('.tab').forEach(button => button.addEventListener('click', () => {
    state.filter = button.dataset.filter;
    document.querySelectorAll('.tab').forEach(tab => { const active = tab === button; tab.classList.toggle('active', active); tab.setAttribute('aria-pressed', String(active)); });
    render();
  }));
  $('search').addEventListener('input', event => { state.query = event.target.value; render(); });
  $('prev').addEventListener('click', () => show(state.current - 1, true));
  $('next').addEventListener('click', () => show(state.current + 1, true));
  $('copy-link').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(location.href); $('copy-status').textContent = 'Link copied.'; $('copy-link').firstChild.textContent = 'COPIED '; }
    catch (_) { $('copy-status').textContent = 'Copy the URL from your browser address bar.'; }
  });
  video.addEventListener('error', () => { $('player-error').hidden = false; });
  fetch('catalog.json').then(response => { if (!response.ok) throw Error(response.status); return response.json(); }).then(items => {
    if (!Array.isArray(items) || !items.length) throw Error('Empty catalog');
    state.videos = items;
    const id = new URL(location.href).searchParams.get('video');
    const selected = Math.max(0, items.findIndex(v => v.id === id));
    render(); show(selected);
  }).catch(() => { $('load-error').hidden = false; $('results').textContent = 'COLLECTION UNAVAILABLE'; });
})();
