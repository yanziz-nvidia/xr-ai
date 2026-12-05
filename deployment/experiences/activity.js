// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// Local viewer only. Shared sample controls remain the authority for deployment.
(() => {
  let snapshot = null, participant = '*', participantChosen = false, run = '', polling = false, statusAvailable = true, participantOptions = '';
  let media = null, mediaAt = 0, videoShown = false, videoConsent = null, imageUrl = '', imageDeadline = null, videoGeneration = 0, videoSource = '', frameRequest = null, mediaPolling = false, runtimeIdentity = '';
  const title = value => String(value || '').replace(/-(example|sample|demo)$/, '').replace(/-/g, ' ').replace(/\b\w+/g, word => ['xr', 'ai', 'vlm'].includes(word.toLowerCase()) ? word.toUpperCase() : word[0].toUpperCase() + word.slice(1));
  const person = value => value == null ? 'Unscoped' : String(value);
  const time = value => { const stamp = new Date(value); return value && !Number.isNaN(stamp.getTime()) ? stamp.toLocaleTimeString() : ''; };
  // These aliases describe shared SDK operations, never sample-specific topology.
  const aliases = {'voice.stt': ['Speech recognition', 'input'], 'voice.tts': ['Speech output', 'output'], 'routing.turn': ['Request', 'request'], 'voice.response': ['Prepare response', 'output'], 'conversation.destination-route': ['Routing', 'routing'], 'xr-ai-vlm': ['Vision model', 'model'], 'get_current_frame': ['Get camera frame', 'tool']};
  const cleanName = value => title(String(value || 'Work').replace(/^agent:/, '').split(/[.:]/).at(-1).replace(/_/g, ' '));
  function descriptor(node) {
    if (String(node.name).startsWith('agent:') && /(?:^|\.)participant-(?:joined|left)$/.test(node.topic || '')) return null;
    if (Object.hasOwn(aliases, node.name)) { const [label, kind] = aliases[node.name]; return {key: node.name, label, kind, shared: true}; }
    if (node.category === 'function' || /^runtime\.|routing.control-output|conversation.response-started|conversation.intent-acknowledgment/.test(node.name || '')) return null;
    const kind = {agent: 'agent', llm: 'model', tool: 'tool'}[node.category];
    return kind ? {key: kind + ':' + node.name, label: cleanName(node.name), kind} : null;
  }
  function videoParticipant() { return participant === '*' ? null : JSON.parse(participant); }
  function videoTrack() {
    if (participant !== '*') return media?.participants?.find(item => item.id === videoParticipant());
    const live = (media?.participants || []).filter(receiving);
    return live.length === 1 ? live[0] : null;
  }
  function receiving(track) { return Boolean(statusAvailable && ['ready', 'starting'].includes(view?.process.state) && track?.receiving && Number.isFinite(track.age_ms) && track.age_ms + Date.now() - mediaAt <= 2000); }
  function drawActivity() {
    const people = [...new Set([...(snapshot?.participants || []), ...(media?.participants || []).map(item => item.id)])];
    if (!people.some(value => JSON.stringify(value) === participant)) participant = '*';
    const explicit = people.filter(value => value != null);
    if (!participantChosen && explicit.length === 1 && media) { participant = JSON.stringify(explicit[0]); participantChosen = true; }
    $('activityParticipantLabel').hidden = people.length < 2;
    const options = '<option value="*">All participants</option>' + people.map(value => `<option value="${E(JSON.stringify(value))}">${E(person(value))}</option>`).join('');
    if (options !== participantOptions) { participantOptions = options; $('activityParticipant').innerHTML = options; }
    if ($('activityParticipant').value !== participant) $('activityParticipant').value = participant;
    const visible = item => participant === '*' || JSON.stringify(item.participant_id ?? null) === participant;
    const records = (snapshot?.nodes || []).filter(visible), events = (snapshot?.events || []).filter(visible);
    const byId = new Map(records.map(node => [node.id, node])), components = new Map();
    const identify = descriptor;
    for (const node of records) { const info = identify(node); if (info) { if (!components.has(info.key)) components.set(info.key, {...info, scopes: []}); components.get(info.key).scopes.push(node); } }
    const tracks = (media?.participants || []).filter(item => participant === '*' || item.id === videoParticipant());
    if (tracks.length) components.set('media:video', {key: 'media:video', label: 'Video input', kind: 'input', scopes: [], media: true, receiving: tracks.some(receiving)});
    const calls = new Map();
    for (const node of records) {
      const to = identify(node)?.key; let parent = byId.get(node.parent_id), hops = 0;
      while (to && parent && hops++ < 16 && parent.participant_id === node.participant_id) {
        const from = identify(parent)?.key;
        if (from && from !== to) { const key = from + ':' + to, age = Date.now() - Date.parse(node.timestamp), active = node.status === 'running' || node.status === 'completed' && age >= 0 && age < 2500; if (!calls.has(key) || active) calls.set(key, {from, to, active}); break; }
        parent = byId.get(parent.parent_id);
      }
    }
    const layers = new Map(), edges = [...calls.values()];
    for (const key of components.keys()) if (!edges.some(edge => edge.to === key)) layers.set(key, 0);
    if (!layers.size && components.size) layers.set(components.keys().next().value, 0);
    for (let step = 0; step < components.size; step++) for (const edge of edges) if (layers.has(edge.from) && !layers.has(edge.to)) layers.set(edge.to, layers.get(edge.from) + 1);
    for (const key of components.keys()) if (!layers.has(key)) layers.set(key, 0);
    const last = Math.max(0, ...layers.values());
    for (const [key, info] of components) if (info.kind === 'output' && !edges.some(edge => edge.from === key)) layers.set(key, last + 1);
    const columns = new Map();
    for (const [key, layer] of layers) { if (!columns.has(layer)) columns.set(layer, []); columns.get(layer).push(key); }
    const positions = new Map();
    for (const [layer, keys] of columns) keys.forEach((key, row) => positions.set(key, [100 + layer * 205, 45 + row * 92]));
    const width = Math.max(360, 200 + Math.max(0, ...layers.values()) * 205), height = Math.max(100, Math.max(0, ...[...columns.values()].map(keys => keys.length)) * 92);
    const curve = (from, to) => { const [x, y] = positions.get(from), [tx, ty] = positions.get(to), dx = x < tx ? 82 : -82, mid = (x + tx) / 2; return x === tx ? `M ${x + 82} ${y} C ${x + 130} ${y},${tx + 130} ${ty},${tx + 82} ${ty}` : `M ${x + dx} ${y} C ${mid} ${y},${mid} ${ty},${tx - dx} ${ty}`; };
    const callSvg = edges.map(call => `<path class="flow-call" data-from="${E(call.from)}" data-to="${E(call.to)}" data-active="${call.active}" marker-end="url(#${call.active ? 'flowArrow' : 'flowIdleArrow'})" d="${curve(call.from, call.to)}"><title>Traced invocation</title></path>`).join('');
    let routeDescription = '';
    const nodeSvg = [...components].map(([id, info]) => {
      const {label, scopes} = info, [x, y] = positions.get(id), latest = [...scopes].sort((a, b) => String(b.timestamp).localeCompare(String(a.timestamp)))[0];
      const running = scopes.filter(scope => scope.status === 'running').length, state = info.media ? info.receiving ? 'receiving' : 'unknown' : running ? 'running' : latest?.status || 'unknown';
      const recent = !running && latest?.status === 'completed' && Date.now() - Date.parse(latest.timestamp) < 2500;
      const caption = info.media ? info.receiving ? 'Receiving frames' : 'No recent frames' : running ? 'Working' : ({completed: 'Completed', cancelled: 'Interrupted', failed: 'Failed', unknown: 'Trace unavailable'}[state] || 'Observed');
      const type = {agent: 'Agent', model: 'Model', tool: 'Tool', request: 'Router', routing: 'Router', output: 'Output', input: 'Input'}[info.kind] || 'Component';
      // Only an explicit decision inside this exact router scope identifies a route.
      const decision = info.kind === 'routing' && latest ? events.filter(event => event.name === 'conversation.destination-route-choice' && event.parent_id === latest.id && event.participant_id === latest.participant_id && Object.hasOwn(event, 'selected_destination')).sort((a, b) => String(b.timestamp).localeCompare(String(a.timestamp)))[0] : null;
      const destination = decision?.selected_destination;
      const route = decision && (destination === null ? 'No route selected' : /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(destination || '') ? (participant === '*' && people.length > 1 ? 'Last → ' : 'Selected → ') + title(destination) : '');
      if (route) routeDescription = `Last route · ${person(decision.participant_id)} · ${route} · ${time(decision.timestamp)}`;
      const subtitle = route || `${type} · ${caption}`;
      return `<g class="flow-node" data-component="${E(id)}" data-state="${state}" data-recent="${recent}"><title>${E(type)}: ${E(label)} · ${E(caption)}${route ? ' · ' + E(route) : ''}</title><rect x="${x - 82}" y="${y - 30}" width="164" height="60" rx="7"/><text class="flow-label" x="${x}" y="${y - 5}" text-anchor="middle">${E(label.length > 21 ? label.slice(0, 20) + '…' : label)}</text><text class="flow-state" x="${x}" y="${y + 15}" text-anchor="middle">${E(subtitle.length > 27 ? subtitle.slice(0, 26) + '…' : subtitle)}</text></g>`;
    }).join('');
    $('activityRoute').textContent = routeDescription;
    $('activityNodes').innerHTML = components.size ? `<svg viewBox="0 0 ${width} ${height}" style="width:${width}px;max-width:100%;min-width:${Math.min(width, 640)}px" role="img" aria-label="Observed backend component flow"><defs>${['flowArrow', 'flowIdleArrow'].map((id, i) => `<marker id="${id}" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path d="M0 0L7 3.5L0 7Z" fill="${i ? '#454a4d' : '#91c733'}"/></marker>`).join('')}</defs>${callSvg}${nodeSvg}</svg>` : '';
    $('activityStatus').textContent = snapshot?.partial ? 'Partial trace · some activity is unavailable.' : view?.process.state === 'starting' ? 'Waiting for models and agents to become ready.' : snapshot?.state === 'unavailable' ? 'No backend activity source yet.' : snapshot?.state === 'stopped' ? 'Last observed component activity.' : records.length ? (people.length > 1 && participant === '*' ? 'All participants · aggregated activity.' : 'Live component activity · background work can run in parallel.') : 'Connect a client and try an interaction to see the flow.';
    $('activityEvents').innerHTML = events.slice(-30).reverse().map(event => `<li>${E(event.name)}<small>${E(person(event.participant_id))} · ${E(event.phase || 'event')} · ${E(time(event.timestamp))}</small></li>`).join('');
    drawVideo();
  }
  function clearVideo(disable = false) {
    videoGeneration++; frameRequest?.abort(); frameRequest = null;
    clearTimeout(imageDeadline); imageDeadline = null;
    if (imageUrl) URL.revokeObjectURL(imageUrl); imageUrl = '';
    $('videoFrame').removeAttribute('src'); $('videoFrame').hidden = true;
    if (disable) { videoShown = false; videoConsent = null; }
  }
  function drawVideo() {
    const track = videoTrack(), fresh = receiving(track);
    const source = track ? JSON.stringify([media.run_id, track.id, track.track_id]) : '';
    if (videoSource && source !== videoSource) clearVideo(true);
    videoSource = source;
    if (!fresh && (imageUrl || frameRequest)) clearVideo();
    $('videoToggle').textContent = videoShown ? 'Hide preview' : 'Show preview';
    $('videoToggle').disabled = !videoShown && (!track || !fresh);
    $('videoStatus').textContent = videoShown ? fresh ? imageUrl ? `Sampled received view · ${person(track.id)} · ${track.width}×${track.height}` : 'Waiting for a received frame…' : 'No recent frames. Preview cleared.' : fresh ? `Receiving video from ${person(track.id)} · preview off` : participant === '*' && (media?.participants || []).some(receiving) ? 'Multiple cameras are receiving video. Choose a participant to preview.' : media?.error || 'No recent video received from the selected source.';
  }
  async function refreshVideoStatus() {
    if (mediaPolling) return; mediaPolling = true;
    const request = new AbortController(), deadline = setTimeout(() => request.abort(), 5000);
    try {
      const next = await api('/api/video', {signal: request.signal});
      if (next.sample && next.sample !== view?.process.sample) { clearVideo(true); return; }
      if (media && next.run_id !== media.run_id) { clearVideo(true); participantChosen = false; }
      media = next; mediaAt = Date.now(); drawActivity();
    } catch (_error) { media = null; clearVideo(true); drawActivity(); $('videoStatus').textContent = 'Received video is unavailable.'; }
    finally { clearTimeout(deadline); mediaPolling = false; }
  }
  async function refreshFrame() {
    const track = videoTrack();
    if (!videoShown || !receiving(track) || !statusAvailable || media?.run_id !== run) { if (imageUrl) clearVideo(); drawVideo(); return; }
    const consent = videoConsent;
    if (!consent || consent.run !== run || consent.sample !== view?.process.sample || consent.participant !== track.id || consent.track !== track.track_id) { clearVideo(true); drawVideo(); return; }
    if (frameRequest) return;
    const generation = videoGeneration, identity = runtimeIdentity, selected = participant, started = Date.now(), request = new AbortController(); frameRequest = request;
    const deadline = setTimeout(() => request.abort(), 3000);
    try {
      const query = Object.entries(consent).map(([key, value]) => encodeURIComponent(key) + '=' + encodeURIComponent(value)).join('&');
      const response = await fetch('/api/video/frame?' + query, {headers: {'X-XR-AI-Request': '1'}, signal: request.signal, cache: 'no-store'});
      if (response.status === 429) return;
      if (!response.ok || !response.headers.get('Content-Type')?.startsWith('image/jpeg')) throw Error('frame unavailable');
      const frameRun = response.headers.get('X-XR-AI-Run'), frameSample = response.headers.get('X-XR-AI-Sample');
      if (frameRun !== consent.run || frameSample !== consent.sample || response.headers.get('X-XR-AI-Track') !== consent.track) throw Error('frame identity changed');
      const ageHeader = response.headers.get('X-XR-AI-Frame-Age'), frameAge = Number(ageHeader);
      if (ageHeader == null || !Number.isFinite(frameAge) || frameAge < 0) throw Error('frame freshness unavailable');
      const blob = await response.blob();
      const remaining = 2000 - frameAge - (Date.now() - started);
      if (remaining <= 0) throw Error('stale frame');
      if (generation !== videoGeneration || identity !== runtimeIdentity || selected !== participant || !videoShown || !receiving(videoTrack())) return;
      const previous = imageUrl; imageUrl = URL.createObjectURL(blob); $('videoFrame').src = imageUrl; $('videoFrame').hidden = false;
      if (previous) URL.revokeObjectURL(previous);
      clearTimeout(imageDeadline);
      const shownUrl = imageUrl;
      imageDeadline = setTimeout(() => { if (imageUrl === shownUrl) { clearVideo(); drawVideo(); } }, remaining);
      drawVideo();
    } catch (_error) { if (generation === videoGeneration) { clearVideo(true); drawVideo(); $('videoStatus').textContent = 'Preview cleared. Check the source and enable preview again.'; } }
    finally { clearTimeout(deadline); if (frameRequest === request) frameRequest = null; }
  }
  const previousRender = render;
  render = value => {
    previousRender(value);
    const process = value.process, inventory = value.inventory, active = inventory.demos.find(item => item.id === process.sample);
    const identity = inventory.commit + ':' + process.sample;
    if (runtimeIdentity !== identity || !['ready', 'starting'].includes(process.state)) { clearVideo(true); if (runtimeIdentity !== identity) { media = null; participantChosen = false; } runtimeIdentity = identity; }
    $('experienceTitle').textContent = title(active?.name || process.sample) || 'XR AI Experiences';
    $('experienceDescription').textContent = active?.description || 'Choose an experience to run on this host.';
    $('experienceStatus').textContent = statusAvailable ? ({starting: 'Starting', ready: 'Ready to connect', failed: 'Failed', stopped: 'Stopped'}[process.state] || 'Unknown') : 'Status unavailable';
    $('experienceStatus').dataset.state = statusAvailable ? process.state : 'unknown';
    if (process.state === 'failed' && statusAvailable) $('experienceStatus').innerHTML = '<a href="#serverLogs">Failed · view details</a>';
    $('experienceRevision').textContent = `${inventory.revision || 'Selected revision'} · ${(inventory.commit || '').slice(0, 12)}`;
    for (const radio of document.querySelectorAll('#demos [name=sample]')) radio.parentElement.dataset.active = String(radio.value === process.sample);
    $('start').textContent = 'Deploy selected';
    $('experienceHardware').textContent = (inventory.gpus || []).map(gpu => `${gpu.name} · ${Number.isFinite(gpu.memory_mib) ? (gpu.memory_mib / 1024).toFixed(1) + ' GiB' : 'Memory unavailable'} · NVENC ${gpu.nvenc ? 'available' : 'unavailable'}`).join('; ') + ` · Driver ${inventory.driver_version || 'unknown'}`;
    $('experienceCertificate').textContent = `Development Root CA · SHA-256: ${inventory.root_ca_sha256 || 'Available after startup'}`;
    if (snapshot && snapshot.sample !== process.sample) snapshot = null;
    if (snapshot && !['ready', 'starting'].includes(process.state)) snapshot = {...snapshot, state: 'stopped', nodes: snapshot.nodes.map(node => node.status === 'running' ? {...node, status: 'unknown'} : node)};
    drawActivity();
  };
  const previousApi = api;
  api = async (path, options) => {
    try { const result = await previousApi(path, options); if (path === '/api/status') statusAvailable = true; return result; }
    catch (error) { if (path === '/api/status') { statusAvailable = false; snapshot = null; clearVideo(true); $('experienceStatus').textContent = 'Status unavailable'; $('experienceStatus').dataset.state = 'unknown'; drawActivity(); } throw error; }
  };
  async function refreshActivity() {
    if (polling) return; polling = true;
    const request = new AbortController(), deadline = setTimeout(() => request.abort(), 5000);
    try {
      const next = await api('/api/activity', {signal: request.signal});
      if (!statusAvailable) throw Error('status unavailable'); if (next.sample !== view?.process.sample) return;
      if (next.run_id !== run) { clearVideo(true); participant = '*'; participantChosen = false; } run = next.run_id; snapshot = next; drawActivity();
    } catch (_error) { snapshot = null; drawActivity(); $('activityStatus').textContent = 'Live activity is temporarily unavailable.'; }
    finally { clearTimeout(deadline); polling = false; }
  }
  $('activityParticipant').onchange = event => { clearVideo(true); participant = event.target.value; participantChosen = true; drawActivity(); };
  $('videoToggle').onclick = () => { if (videoShown) clearVideo(true); else { const track = videoTrack(); if (!receiving(track) || !track.track_id) return; videoConsent = {participant: track.id, run, sample: view.process.sample, track: track.track_id}; videoShown = true; videoGeneration++; refreshFrame(); } drawVideo(); };
  if (view) render(view);
  refreshActivity(); refreshVideoStatus(); setInterval(refreshActivity, 1500); setInterval(refreshVideoStatus, 1500); setInterval(refreshFrame, 500);
})();
