// music-player.ts - Web Audio API soundtrack & stem player widget plugin for WebDoc.
// Supports multi-track playlists and single-track cards, sample-accurate waveform scrubbing
// over HTTP/1.0, real-time 60 FPS frequency spectrum visualization, and track notes inspection.
// Enable with "plugins": ["music-player"] in config.json.

import { registerWidget } from '../js/widgets.js';
import type { WidgetContext } from '../js/widgets.js';
import { registerBlockRenderer } from '../js/blocks.js';
import { resolveResourceUrl } from '../js/doclinks.js';

const STYLE_ATTR = 'data-wd-music-player-style';
const EXTERNAL_SCHEME = /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i;
const PEAK_BINS = 160;

export interface TrackSpec {
  title: string;
  url: string;
  rawSrc: string;
  context: string;
  faction: string;
  bpm: string;
  keySig: string;
  durationHint: string;
  description: string;
  prompt: string;
}

export interface PlayerConfig {
  title: string;
  subtitle: string;
  loopMode: 'all' | 'one' | 'off';
  tracks: TrackSpec[];
}

interface CachedDecode {
  buffer: AudioBuffer;
  peaks: Float32Array;
}

interface PlayerState {
  config: PlayerConfig;
  activeIndex: number;
  playing: boolean;
  muted: boolean;
  volume: number;
  loopMode: 'all' | 'one' | 'off';
  audioCtx?: AudioContext;
  gainNode?: GainNode;
  analyser?: AnalyserNode;
  sourceNode?: AudioBufferSourceNode;
  freqBins?: Uint8Array<ArrayBuffer>;
  startedAtCtxTime: number;
  pausedOffsetSec: number;
  currentBuffer?: AudioBuffer;
  currentPeaks?: Float32Array;
  loadToken: number;
  rafId: number;
  hoverRatio: number;
  cache: Map<string, CachedDecode>;
  // DOM refs
  numPill: HTMLElement;
  trackTitleEl: HTMLElement;
  badgesEl: HTMLElement;
  canvas: HTMLCanvasElement;
  statusEl: HTMLElement;
  playBtn: HTMLButtonElement;
  loopBtn: HTMLButtonElement;
  muteBtn: HTMLButtonElement;
  volInput: HTMLInputElement;
  clockEl: HTMLElement;
  dlLink: HTMLAnchorElement;
  detailsEl: HTMLDetailsElement;
  descEl: HTMLElement;
  promptEl: HTMLElement;
  rowBtns: HTMLButtonElement[];
  rowDurEls: HTMLElement[];
}

const states = new WeakMap<HTMLElement, PlayerState>();
const activePlayers = new Set<PlayerState>();

function ensureStyles(): void {
  if (typeof document === 'undefined' || !document.head) return;
  if (document.head.querySelector(`link[${STYLE_ATTR}]`)) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.setAttribute(STYLE_ATTR, '1');
  try {
    link.href = new URL('./music-player/music-player.css', import.meta.url).href;
  } catch {
    link.href = '/thirdpartyrenderer/music-player/music-player.css';
  }
  document.head.append(link);
}

export function resolveAudioUrl(docId: string, raw: unknown): string {
  const s = String(raw || '').trim();
  if (!s) throw new Error('Audio track path is empty');
  if (EXTERNAL_SCHEME.test(s)) {
    throw new Error('Only same-origin document audio paths are supported: ' + s);
  }
  if (s.startsWith('/')) {
    if (!s.startsWith('/docs/')) {
      throw new Error('Root-relative audio paths must start with /docs/: ' + s);
    }
    return s;
  }
  const resolved = resolveResourceUrl(docId, s);
  if (!resolved) throw new Error('Could not resolve audio path: ' + s);
  return resolved;
}

export function formatClock(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) sec = 0;
  const whole = Math.floor(sec);
  const m = Math.floor(whole / 60);
  const s = whole % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function parseTrack(docId: string, item: Record<string, unknown>, idx: number): TrackSpec {
  const rawSrc = String(item.src || item.url || item.file || '').trim();
  const url = resolveAudioUrl(docId, rawSrc);
  const bpmRaw = item.bpm !== undefined && item.bpm !== null ? String(item.bpm).trim() : '';
  const bpm = bpmRaw && !/bpm$/i.test(bpmRaw) ? `${bpmRaw} BPM` : bpmRaw;
  return {
    title: String(item.title || item.name || `Track ${idx + 1}`).trim(),
    url,
    rawSrc,
    context: String(item.context || item.phase || item.scene || '').trim(),
    faction: String(item.artist || item.tag || item.faction || '').trim(),
    bpm,
    keySig: String(item.key || item.scale || item.mode || '').trim(),
    durationHint: String(item.duration || '').trim(),
    description: String(item.description || item.notes || '').trim(),
    prompt: String(item.prompt || '').trim(),
  };
}

export function normalizePlayerConfig(docId: string, options: Record<string, unknown>): PlayerConfig {
  const tracks: TrackSpec[] = [];
  if (Array.isArray(options.tracks)) {
    options.tracks.forEach((raw, idx) => {
      if (raw && typeof raw === 'object') {
        tracks.push(parseTrack(docId, raw as Record<string, unknown>, idx));
      }
    });
  } else if (options.src || options.url || options.file) {
    tracks.push(parseTrack(docId, options, 0));
  }
  if (!tracks.length) {
    throw new Error('music-player requires either "src" or a non-empty "tracks" array');
  }
  const loopRaw = String(options.loop || 'all').toLowerCase();
  const loopMode: 'all' | 'one' | 'off' =
    loopRaw === 'one' || loopRaw === 'single' || loopRaw === 'true'
      ? 'one'
      : loopRaw === 'off' || loopRaw === 'false' || loopRaw === 'none'
        ? 'off'
        : 'all';
  return {
    title: String(options.title || 'Audio Playlist').trim(),
    subtitle: String(options.subtitle || '').trim(),
    loopMode,
    tracks,
  };
}

export function computePeaks(buffer: Pick<AudioBuffer, 'numberOfChannels' | 'getChannelData'>, bins = PEAK_BINS): Float32Array {
  const out = new Float32Array(bins);
  const ch0 = buffer.getChannelData(0);
  const ch1 = buffer.numberOfChannels > 1 ? buffer.getChannelData(1) : ch0;
  const total = ch0.length;
  if (!total) return out;
  const block = Math.max(1, Math.floor(total / bins));
  let maxPeak = 0.01;
  for (let b = 0; b < bins; b++) {
    const start = b * block;
    const end = Math.min(total, start + block);
    const stride = Math.max(1, Math.floor((end - start) / 64));
    let sumSq = 0;
    let count = 0;
    let localPeak = 0;
    for (let i = start; i < end; i += stride) {
      const v = 0.5 * (Math.abs(ch0[i]) + Math.abs(ch1[i]));
      if (v > localPeak) localPeak = v;
      sumSq += v * v;
      count++;
    }
    const rms = count > 0 ? Math.sqrt(sumSq / count) : 0;
    const blended = 0.65 * rms + 0.35 * localPeak;
    out[b] = blended;
    if (blended > maxPeak) maxPeak = blended;
  }
  for (let b = 0; b < bins; b++) {
    out[b] = Math.max(0.08, Math.min(1, out[b] / maxPeak));
  }
  return out;
}

function currentPlayPosition(st: PlayerState): number {
  const dur = st.currentBuffer?.duration || 0;
  if (!st.playing || !st.audioCtx) {
    return Math.min(dur || Infinity, Math.max(0, st.pausedOffsetSec));
  }
  const elapsed = st.pausedOffsetSec + (st.audioCtx.currentTime - st.startedAtCtxTime);
  if (dur > 0 && st.loopMode === 'one') {
    return elapsed % dur;
  }
  return dur > 0 ? Math.min(dur, elapsed) : elapsed;
}

function stopSourceNode(st: PlayerState, recordOffset: boolean): void {
  if (recordOffset && st.playing && st.audioCtx) {
    const dur = st.currentBuffer?.duration || 0;
    const raw = st.pausedOffsetSec + (st.audioCtx.currentTime - st.startedAtCtxTime);
    st.pausedOffsetSec = dur > 0 ? (st.loopMode === 'one' ? raw % dur : Math.min(dur, raw)) : 0;
  }
  if (st.sourceNode) {
    st.sourceNode.onended = null;
    try { st.sourceNode.stop(); } catch { /* already stopped */ }
    try { st.sourceNode.disconnect(); } catch { /* ignore */ }
    st.sourceNode = undefined;
  }
  st.playing = false;
  if (st.rafId) {
    cancelAnimationFrame(st.rafId);
    st.rafId = 0;
  }
}

function pauseOtherPlayers(except: PlayerState): void {
  for (const other of activePlayers) {
    if (other !== except && other.playing) {
      stopSourceNode(other, true);
      syncTransportLabels(other);
      drawWaveform(other);
    }
  }
}

function syncTransportLabels(st: PlayerState): void {
  st.playBtn.textContent = st.playing ? 'Pause' : 'Play';
  st.playBtn.setAttribute('aria-pressed', String(st.playing));
  const loopLabel =
    st.loopMode === 'one' ? 'Loop: Track' : st.loopMode === 'all' ? 'Loop: All' : 'Loop: Off';
  st.loopBtn.textContent = loopLabel;
  st.loopBtn.setAttribute('aria-pressed', String(st.loopMode !== 'off'));
  st.muteBtn.textContent = st.muted ? 'Muted' : 'Audio';
  st.muteBtn.setAttribute('aria-pressed', String(st.muted));
  const dur = st.currentBuffer?.duration || 0;
  const pos = currentPlayPosition(st);
  st.clockEl.textContent = `${formatClock(pos)} / ${dur > 0 ? formatClock(dur) : '--:--'}`;
}

function drawWaveform(st: PlayerState): void {
  const canvas = st.canvas;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const w = Math.max(240, canvas.clientWidth || 640);
  const h = Math.max(64, canvas.clientHeight || 86);
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const g = canvas.getContext('2d');
  if (!g) return;
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);

  // Subtle horizontal center baseline
  const midY = h * 0.54;
  g.strokeStyle = 'rgba(56, 189, 248, 0.14)';
  g.lineWidth = 1;
  g.beginPath();
  g.moveTo(0, midY);
  g.lineTo(w, midY);
  g.stroke();

  // Live FFT background glow when playing
  if (st.playing && st.analyser && st.freqBins) {
    st.analyser.getByteFrequencyData(st.freqBins);
    const nBins = 48;
    const bw = w / nBins;
    g.fillStyle = 'rgba(16, 185, 129, 0.16)';
    for (let i = 0; i < nBins; i++) {
      const val = st.freqBins[i] / 255;
      const bh = val * (h * 0.82);
      g.fillRect(i * bw + 1, h - bh, Math.max(1, bw - 2), bh);
    }
  }

  const peaks = st.currentPeaks;
  const dur = st.currentBuffer?.duration || 0;
  const progress = dur > 0 ? Math.max(0, Math.min(1, currentPlayPosition(st) / dur)) : 0;

  const count = peaks ? peaks.length : PEAK_BINS;
  const step = w / count;
  const barW = Math.max(1.5, step * 0.66);

  for (let i = 0; i < count; i++) {
    const amp = peaks ? peaks[i] : 0.12 + 0.06 * Math.sin(i * 0.25);
    const halfH = Math.max(2, amp * (h * 0.40));
    const bx = i * step + (step - barW) * 0.5;
    const ratio = (i + 0.5) / count;
    if (dur > 0 && ratio <= progress) {
      g.fillStyle = '#38bdf8';
    } else if (st.hoverRatio >= 0 && ratio <= st.hoverRatio) {
      g.fillStyle = 'rgba(125, 211, 252, 0.52)';
    } else {
      g.fillStyle = 'rgba(100, 116, 139, 0.42)';
    }
    g.fillRect(bx, midY - halfH, barW, halfH * 1.75);
  }

  // Playhead cursor line
  if (dur > 0) {
    const px = progress * w;
    g.strokeStyle = '#34d399';
    g.lineWidth = 2;
    g.beginPath();
    g.moveTo(px, 4);
    g.lineTo(px, h - 4);
    g.stroke();
  }
}

function tickFrame(st: PlayerState): void {
  if (!st.playing) return;
  syncTransportLabels(st);
  drawWaveform(st);
  st.rafId = requestAnimationFrame(() => tickFrame(st));
}

function ensureAudioGraph(st: PlayerState, wantRunning = false): AudioContext {
  if (!st.audioCtx) {
    const Ctor = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    const ctx = new Ctor();
    const gain = ctx.createGain();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 128;
    analyser.smoothingTimeConstant = 0.78;
    gain.gain.value = st.muted ? 0 : st.volume;
    gain.connect(analyser);
    analyser.connect(ctx.destination);
    st.audioCtx = ctx;
    st.gainNode = gain;
    st.analyser = analyser;
    st.freqBins = new Uint8Array(analyser.frequencyBinCount);
  }
  if (wantRunning && st.audioCtx.state === 'suspended') {
    void st.audioCtx.resume();
  }
  return st.audioCtx;
}

function syncTrackHeaderDom(st: PlayerState): void {
  const tr = st.config.tracks[st.activeIndex];
  if (!tr) return;
  st.numPill.textContent = String(st.activeIndex + 1).padStart(2, '0');
  st.trackTitleEl.textContent = tr.title;
  st.badgesEl.replaceChildren();
  const makeTag = (txt: string, emerald = false) => {
    const span = document.createElement('span');
    span.className = emerald ? 'wd-mp-tag wd-mp-tag-emerald' : 'wd-mp-tag';
    span.textContent = txt;
    return span;
  };
  if (tr.context) st.badgesEl.append(makeTag(tr.context, true));
  if (tr.faction) st.badgesEl.append(makeTag(tr.faction));
  if (tr.bpm) st.badgesEl.append(makeTag(tr.bpm));
  if (tr.keySig) st.badgesEl.append(makeTag(tr.keySig));

  st.dlLink.href = tr.url;
  const leaf = tr.rawSrc.split('/').pop() || 'track.audio';
  st.dlLink.setAttribute('download', leaf);
  const extMatch = /\.([a-z0-9]{2,5})(?:[?#].*)?$/i.exec(leaf);
  st.dlLink.textContent = extMatch ? extMatch[1].toUpperCase() : 'AUDIO';

  st.descEl.textContent = tr.description || '';
  st.descEl.hidden = !tr.description;
  st.promptEl.textContent = tr.prompt ? `Prompt: "${tr.prompt}"` : '';
  st.promptEl.hidden = !tr.prompt;
  st.detailsEl.hidden = !tr.description && !tr.prompt;

  st.rowBtns.forEach((btn, idx) => {
    if (idx === st.activeIndex) btn.setAttribute('aria-current', 'true');
    else btn.removeAttribute('aria-current');
  });
}

async function loadTrackBuffer(
  st: PlayerState,
  index: number,
  signal: AbortSignal,
): Promise<CachedDecode | undefined> {
  const tr = st.config.tracks[index];
  if (!tr) return undefined;
  const hit = st.cache.get(tr.url);
  if (hit) return hit;

  st.statusEl.textContent = `Loading ${tr.title}…`;
  st.statusEl.hidden = false;

  const res = await fetch(tr.url, { credentials: 'same-origin', signal });
  if (!res.ok) {
    throw new Error(`Audio file could not be loaded (${res.status}): ${tr.rawSrc}`);
  }
  const bytes = await res.arrayBuffer();
  if (signal.aborted) return undefined;
  const audioCtx = ensureAudioGraph(st);
  const buffer = await audioCtx.decodeAudioData(bytes.slice(0));
  const peaks = computePeaks(buffer);
  const entry: CachedDecode = { buffer, peaks };
  if (st.cache.size >= 4) {
    const oldest = st.cache.keys().next().value;
    if (oldest) st.cache.delete(oldest);
  }
  st.cache.set(tr.url, entry);
  const durEl = st.rowDurEls[index];
  if (durEl) durEl.textContent = formatClock(buffer.duration);
  st.statusEl.hidden = true;
  return entry;
}

function startPlaybackFromOffset(st: PlayerState, offsetSec: number, signal: AbortSignal): void {
  if (!st.currentBuffer || !st.gainNode) return;
  const audioCtx = ensureAudioGraph(st, true);
  pauseOtherPlayers(st);
  stopSourceNode(st, false);

  const clamped = Math.max(0, Math.min(st.currentBuffer.duration - 0.01, offsetSec));
  const src = audioCtx.createBufferSource();
  src.buffer = st.currentBuffer;
  src.loop = st.loopMode === 'one';
  src.connect(st.gainNode);

  st.pausedOffsetSec = clamped;
  st.startedAtCtxTime = audioCtx.currentTime;
  st.sourceNode = src;
  st.playing = true;

  src.onended = () => {
    if (st.sourceNode !== src) return;
    st.sourceNode = undefined;
    st.playing = false;
    if (st.rafId) {
      cancelAnimationFrame(st.rafId);
      st.rafId = 0;
    }
    if (st.loopMode === 'all' && st.config.tracks.length > 1) {
      const next = (st.activeIndex + 1) % st.config.tracks.length;
      void selectTrack(st, next, true, signal);
    } else if (st.loopMode === 'all' && st.config.tracks.length === 1) {
      startPlaybackFromOffset(st, 0, signal);
    } else {
      st.pausedOffsetSec = 0;
      syncTransportLabels(st);
      drawWaveform(st);
    }
  };

  src.start(0, clamped);
  syncTransportLabels(st);
  tickFrame(st);
}

async function selectTrack(
  st: PlayerState,
  index: number,
  autoPlay: boolean,
  signal: AbortSignal,
): Promise<void> {
  const token = ++st.loadToken;
  stopSourceNode(st, false);
  st.activeIndex = ((index % st.config.tracks.length) + st.config.tracks.length) % st.config.tracks.length;
  st.pausedOffsetSec = 0;
  st.currentBuffer = undefined;
  st.currentPeaks = undefined;
  syncTrackHeaderDom(st);
  syncTransportLabels(st);
  drawWaveform(st);

  try {
    const decoded = await loadTrackBuffer(st, st.activeIndex, signal);
    if (!decoded || token !== st.loadToken || signal.aborted) return;
    st.currentBuffer = decoded.buffer;
    st.currentPeaks = decoded.peaks;
    syncTransportLabels(st);
    drawWaveform(st);
    if (autoPlay) {
      startPlaybackFromOffset(st, 0, signal);
    }
  } catch (err) {
    if (token !== st.loadToken || signal.aborted) return;
    st.statusEl.textContent = err instanceof Error ? err.message : String(err);
    st.statusEl.hidden = false;
    syncTransportLabels(st);
    drawWaveform(st);
  }
}

function buildPlayerDom(
  docId: string,
  options: Record<string, unknown>,
  signal: AbortSignal,
  guard: <T extends unknown[]>(fn: (...args: T) => void | Promise<void>) => (...args: T) => void,
): { root: HTMLElement; state: PlayerState } {
  ensureStyles();
  const config = normalizePlayerConfig(docId, options);

  const root = document.createElement('section');
  root.className = 'wd-mp';
  root.setAttribute('aria-label', config.title);

  // Header
  const header = document.createElement('div');
  header.className = 'wd-mp-header';
  const titleGroup = document.createElement('div');
  titleGroup.className = 'wd-mp-title-group';
  const kicker = document.createElement('span');
  kicker.className = 'wd-mp-kicker';
  kicker.textContent = config.subtitle;
  kicker.hidden = !config.subtitle;
  const albumTitle = document.createElement('span');
  albumTitle.className = 'wd-mp-album-title';
  albumTitle.textContent = config.title;
  titleGroup.append(kicker, albumTitle);

  const countBadge = document.createElement('span');
  countBadge.className = 'wd-mp-tag';
  countBadge.textContent = `${config.tracks.length} ${config.tracks.length === 1 ? 'TRACK' : 'TRACKS'}`;
  header.append(titleGroup, countBadge);

  // Active Track Row
  const nowRow = document.createElement('div');
  nowRow.className = 'wd-mp-now';
  const trackMain = document.createElement('div');
  trackMain.className = 'wd-mp-track-main';
  const numPill = document.createElement('span');
  numPill.className = 'wd-mp-num-pill';
  const trackTitleEl = document.createElement('span');
  trackTitleEl.className = 'wd-mp-track-title';
  trackMain.append(numPill, trackTitleEl);

  const badgesEl = document.createElement('div');
  badgesEl.className = 'wd-mp-badges';
  nowRow.append(trackMain, badgesEl);

  // Waveform & Spectrum Stage
  const stage = document.createElement('div');
  stage.className = 'wd-mp-stage';
  const canvas = document.createElement('canvas');
  canvas.className = 'wd-mp-canvas';
  canvas.setAttribute('aria-label', 'Audio waveform scrubber');
  const statusEl = document.createElement('div');
  statusEl.className = 'wd-mp-status';
  statusEl.hidden = true;
  stage.append(canvas, statusEl);

  // Transport & Volume Controls
  const controls = document.createElement('div');
  controls.className = 'wd-mp-controls';
  const transport = document.createElement('div');
  transport.className = 'wd-mp-transport';

  const prevBtn = document.createElement('button');
  prevBtn.type = 'button';
  prevBtn.className = 'wd-mp-btn';
  prevBtn.textContent = 'Prev';
  prevBtn.hidden = config.tracks.length <= 1;

  const playBtn = document.createElement('button');
  playBtn.type = 'button';
  playBtn.className = 'wd-mp-btn wd-mp-btn-primary';
  playBtn.textContent = 'Play';

  const nextBtn = document.createElement('button');
  nextBtn.type = 'button';
  nextBtn.className = 'wd-mp-btn';
  nextBtn.textContent = 'Next';
  nextBtn.hidden = config.tracks.length <= 1;

  const loopBtn = document.createElement('button');
  loopBtn.type = 'button';
  loopBtn.className = 'wd-mp-btn';

  const clockEl = document.createElement('span');
  clockEl.className = 'wd-mp-clock';
  clockEl.textContent = '00:00 / --:--';

  transport.append(prevBtn, playBtn, nextBtn, loopBtn, clockEl);

  const rightCtrls = document.createElement('div');
  rightCtrls.className = 'wd-mp-right-ctrls';

  const muteBtn = document.createElement('button');
  muteBtn.type = 'button';
  muteBtn.className = 'wd-mp-btn';
  muteBtn.textContent = 'Audio';

  const volWrap = document.createElement('label');
  volWrap.className = 'wd-mp-vol-wrap';
  const volLbl = document.createElement('span');
  volLbl.textContent = 'Vol';
  const volInput = document.createElement('input');
  volInput.type = 'range';
  volInput.className = 'wd-mp-vol';
  volInput.min = '0';
  volInput.max = '100';
  volInput.value = '85';
  volInput.setAttribute('aria-label', 'Playback volume');
  volWrap.append(volLbl, volInput);

  const dlLink = document.createElement('a');
  dlLink.className = 'wd-mp-dl';
  dlLink.textContent = 'AUDIO';

  rightCtrls.append(muteBtn, volWrap, dlLink);
  controls.append(transport, rightCtrls);

  // Track Notes & Prompt Drawer
  const details = document.createElement('details');
  details.className = 'wd-mp-details';
  const summary = document.createElement('summary');
  summary.textContent = 'Track Notes & Details';
  const detailsBody = document.createElement('div');
  detailsBody.className = 'wd-mp-details-body';
  const descEl = document.createElement('div');
  const promptEl = document.createElement('pre');
  promptEl.className = 'wd-mp-prompt';
  detailsBody.append(descEl, promptEl);
  details.append(summary, detailsBody);

  // Playlist Rows
  const listEl = document.createElement('div');
  listEl.className = 'wd-mp-list';
  listEl.hidden = config.tracks.length <= 1;
  const rowBtns: HTMLButtonElement[] = [];
  const rowDurEls: HTMLElement[] = [];

  const st: PlayerState = {
    config,
    activeIndex: 0,
    playing: false,
    muted: false,
    volume: 0.85,
    loopMode: config.loopMode,
    startedAtCtxTime: 0,
    pausedOffsetSec: 0,
    loadToken: 0,
    rafId: 0,
    hoverRatio: -1,
    cache: new Map(),
    numPill,
    trackTitleEl,
    badgesEl,
    canvas,
    statusEl,
    playBtn,
    loopBtn,
    muteBtn,
    volInput,
    clockEl,
    dlLink,
    detailsEl: details,
    descEl,
    promptEl,
    rowBtns,
    rowDurEls,
  };

  config.tracks.forEach((tr, idx) => {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'wd-mp-row-btn';

    const idxSpan = document.createElement('span');
    idxSpan.className = 'wd-mp-row-idx';
    idxSpan.textContent = String(idx + 1).padStart(2, '0');

    const info = document.createElement('span');
    info.className = 'wd-mp-row-info';
    const rName = document.createElement('span');
    rName.className = 'wd-mp-row-name';
    rName.textContent = tr.title;
    const rSub = document.createElement('span');
    rSub.className = 'wd-mp-row-sub';
    rSub.textContent = [tr.context, tr.faction].filter(Boolean).join(' · ') || tr.rawSrc;
    info.append(rName, rSub);

    const meta = document.createElement('span');
    meta.className = 'wd-mp-row-meta';
    meta.textContent = [tr.bpm, tr.keySig].filter(Boolean).join(' · ');

    const durSpan = document.createElement('span');
    durSpan.className = 'wd-mp-row-dur';
    durSpan.textContent = tr.durationHint || '--:--';

    row.append(idxSpan, info, meta, durSpan);
    row.addEventListener('click', guard(() => {
      if (st.activeIndex === idx && st.currentBuffer) {
        if (st.playing) {
          stopSourceNode(st, true);
          syncTransportLabels(st);
          drawWaveform(st);
        } else {
          startPlaybackFromOffset(st, st.pausedOffsetSec, signal);
        }
      } else {
        void selectTrack(st, idx, true, signal);
      }
    }));
    rowBtns.push(row);
    rowDurEls.push(durSpan);
    listEl.append(row);
  });

  // Event Listeners
  playBtn.addEventListener('click', guard(async () => {
    if (st.playing) {
      stopSourceNode(st, true);
      syncTransportLabels(st);
      drawWaveform(st);
      return;
    }
    if (!st.currentBuffer) {
      await selectTrack(st, st.activeIndex, true, signal);
      return;
    }
    const resumeAt = st.pausedOffsetSec >= st.currentBuffer.duration - 0.05 ? 0 : st.pausedOffsetSec;
    startPlaybackFromOffset(st, resumeAt, signal);
  }));

  prevBtn.addEventListener('click', guard(() => {
    if (currentPlayPosition(st) > 3 && st.currentBuffer) {
      startPlaybackFromOffset(st, 0, signal);
    } else {
      void selectTrack(st, st.activeIndex - 1, st.playing, signal);
    }
  }));

  nextBtn.addEventListener('click', guard(() => {
    void selectTrack(st, st.activeIndex + 1, st.playing, signal);
  }));

  loopBtn.addEventListener('click', guard(() => {
    st.loopMode = st.loopMode === 'all' ? 'one' : st.loopMode === 'one' ? 'off' : 'all';
    if (st.sourceNode) st.sourceNode.loop = st.loopMode === 'one';
    syncTransportLabels(st);
  }));

  muteBtn.addEventListener('click', guard(() => {
    st.muted = !st.muted;
    if (st.gainNode) st.gainNode.gain.value = st.muted ? 0 : st.volume;
    syncTransportLabels(st);
  }));

  volInput.addEventListener('input', guard(() => {
    st.volume = Math.max(0, Math.min(1, Number(volInput.value) / 100));
    if (st.volume > 0 && st.muted) st.muted = false;
    if (st.gainNode) st.gainNode.gain.value = st.muted ? 0 : st.volume;
    syncTransportLabels(st);
  }));

  const seekFromPointer = (ev: PointerEvent) => {
    const rect = canvas.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    if (!st.currentBuffer) {
      void selectTrack(st, st.activeIndex, true, signal);
      return;
    }
    const targetSec = ratio * st.currentBuffer.duration;
    if (st.playing) {
      startPlaybackFromOffset(st, targetSec, signal);
    } else {
      st.pausedOffsetSec = targetSec;
      syncTransportLabels(st);
      drawWaveform(st);
    }
  };

  let draggingScrub = false;
  canvas.addEventListener('pointerdown', guard((ev: PointerEvent) => {
    draggingScrub = true;
    canvas.setPointerCapture(ev.pointerId);
    seekFromPointer(ev);
  }));
  canvas.addEventListener('pointermove', guard((ev: PointerEvent) => {
    const rect = canvas.getBoundingClientRect();
    st.hoverRatio = rect.width > 0 ? Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width)) : -1;
    if (draggingScrub) seekFromPointer(ev);
    else if (!st.playing) drawWaveform(st);
  }));
  canvas.addEventListener('pointerup', () => { draggingScrub = false; });
  canvas.addEventListener('pointerleave', () => {
    draggingScrub = false;
    st.hoverRatio = -1;
    if (!st.playing) drawWaveform(st);
  });

  root.append(header, nowRow, stage, controls, details, listEl);
  syncTrackHeaderDom(st);
  syncTransportLabels(st);
  return { root, state: st };
}

function teardownState(st: PlayerState): void {
  stopSourceNode(st, false);
  activePlayers.delete(st);
  st.cache.clear();
  if (st.audioCtx) {
    try { void st.audioCtx.close(); } catch { /* ignore */ }
    st.audioCtx = undefined;
  }
}

registerWidget({
  name: 'music-player',
  displayName: 'Music & Stem Player',
  description: 'Interactive multi-track audio & stem player with Web Audio waveform scrubbing and spectrum display.',
  editor: {
    fields: [
      { name: 'title', label: 'Deck Title', type: 'text', default: 'Audio Playlist' },
      { name: 'subtitle', label: 'Subtitle', type: 'text', default: '' },
      { name: 'src', label: 'Single Track File', type: 'text', hint: 'Relative .mp3/.ogg/.wav path (omit when passing tracks[])' },
      { name: 'loop', label: 'Loop Mode', type: 'select', choices: ['all', 'one', 'off'], default: 'all' },
    ],
  },

  render(ctx: WidgetContext) {
    const built = buildPlayerDom(ctx.docId, ctx.options, ctx.signal, ctx.guard);
    states.set(ctx.host, built.state);
    activePlayers.add(built.state);
    return built.root;
  },

  async mount(ctx: WidgetContext) {
    const st = states.get(ctx.host);
    if (!st) return;
    drawWaveform(st);
    const onResize = () => { if (!st.playing) drawWaveform(st); };
    window.addEventListener('resize', onResize, { signal: ctx.signal });
    // Pre-decode Track 01 waveform quietly so the deck shows real peaks immediately
    await selectTrack(st, 0, false, ctx.signal);
  },

  destroy(ctx: WidgetContext) {
    const st = states.get(ctx.host);
    if (!st) return;
    teardownState(st);
    states.delete(ctx.host);
  },
});

// Also support fenced ```music-player { ...json... } ``` code blocks directly in Markdown!
registerBlockRenderer(
  'music-player',
  (source, ctx) => {
    const docId = String((ctx as unknown as Record<string, unknown>).docId || '');
    const opts = JSON.parse(source || '{}') as Record<string, unknown>;
    const abort = new AbortController();
    const guard = <T extends unknown[]>(fn: (...args: T) => void | Promise<void>) => (...args: T) => {
      try { void Promise.resolve(fn(...args)).catch(() => {}); } catch { /* isolated */ }
    };
    const built = buildPlayerDom(docId, opts, abort.signal, guard);
    activePlayers.add(built.state);
    queueMicrotask(() => {
      drawWaveform(built.state);
      void selectTrack(built.state, 0, false, abort.signal);
    });
    return built.root;
  },
  { label: 'Music Player' },
);
