import { describe, expect, it } from 'vitest';
import { splitMeta } from '/js/catalog.js';
import { scanMetaBlocks } from '/js/meta-blocks.js';
import { widgetDefinition } from '/js/widgets.js';
import {
  computePeaks,
  formatClock,
  normalizePlayerConfig,
  resolveAudioUrl,
} from '../../app/thirdpartyrenderer/music-player.js';
import { widgetHarness } from './widget-harness.js';

describe('music-player URL & config normalization', () => {
  it('resolves relative and /docs/ audio paths and rejects external or non-doc URLs', () => {
    expect(
      resolveAudioUrl('Docs/audio/playlist', './tracks/01-opening-theme.mp3'),
    ).toBe('/docs/Docs/audio/tracks/01-opening-theme.mp3');
    expect(
      resolveAudioUrl('Docs/audio/playlist', '/docs/Docs/audio/tracks/02.ogg'),
    ).toBe('/docs/Docs/audio/tracks/02.ogg');
    expect(() =>
      resolveAudioUrl('Docs/audio/playlist', 'https://evil.example/a.mp3'),
    ).toThrow(/same-origin/i);
    expect(() =>
      resolveAudioUrl('Docs/audio/playlist', 'javascript:alert(1)'),
    ).toThrow(/same-origin/i);
    expect(() =>
      resolveAudioUrl('Docs/audio/playlist', '/api/config'),
    ).toThrow(/\/docs\//i);
  });

  it('normalizes multi-track playlists, neutral defaults, single-track cards, BPM labels, and loop modes', () => {
    const multi = normalizePlayerConfig('Docs/audio/playlist', {
      title: 'Sample Soundtrack',
      loop: 'all',
      tracks: [
        {
          title: 'Opening Theme',
          src: './tracks/01-opening-theme.mp3',
          context: 'Main Menu',
          artist: 'Studio Ensemble',
          bpm: 76,
          key: 'D Dorian',
          prompt: 'Purely instrumental orchestral score',
        },
        {
          title: 'Exploration Cue',
          src: './tracks/02-exploration-cue.ogg',
          bpm: '96 BPM',
          key: 'A Minor',
        },
      ],
    });
    expect(multi.title).toBe('Sample Soundtrack');
    expect(multi.subtitle).toBe('');
    expect(multi.loopMode).toBe('all');
    expect(multi.tracks).toHaveLength(2);
    expect(multi.tracks[0].bpm).toBe('76 BPM');
    expect(multi.tracks[1].bpm).toBe('96 BPM');
    expect(multi.tracks[0].url).toBe('/docs/Docs/audio/tracks/01-opening-theme.mp3');

    const single = normalizePlayerConfig('Docs/audio/playlist', {
      src: './tracks/stem.ogg',
      loop: 'one',
    });
    expect(single.title).toBe('Audio Playlist');
    expect(single.subtitle).toBe('');
    expect(single.tracks).toHaveLength(1);
    expect(single.loopMode).toBe('one');
  });

  it('computes normalized waveform peaks and formats mm:ss clocks cleanly', () => {
    const ch0 = new Float32Array(1600);
    for (let i = 0; i < ch0.length; i++) {
      ch0[i] = Math.sin(i * 0.1) * (i / ch0.length);
    }
    const peaks = computePeaks({
      numberOfChannels: 1,
      getChannelData: () => ch0,
    }, 32);
    expect(peaks).toHaveLength(32);
    expect(Math.max(...peaks)).toBeCloseTo(1, 5);
    expect(Math.min(...peaks)).toBeCloseTo(0.08, 5);
    expect(formatClock(0)).toBe('00:00');
    expect(formatClock(125.9)).toBe('02:05');
  });
});

describe('music-player widget registration & strict CSP DOM', () => {
  it('renders playlist deck with zero inline style attributes, cycles controls, and tears down cleanly', () => {
    const def = widgetDefinition('music-player');
    expect(def).toBeDefined();
    expect(def?.displayName).toBe('Music & Stem Player');

    const host = document.createElement('div');
    const content = document.createElement('div');
    const abort = new AbortController();
    const node = def!.render({
      host,
      options: {
        widget: 'music-player',
        title: 'Sample OST',
        tracks: [
          {
            title: 'Opening Theme',
            src: './tracks/01-opening-theme.ogg',
            context: 'Menu',
            artist: 'Studio',
            bpm: '76 BPM',
            key: 'D Dorian',
            description: 'Spacious front-end theme.',
            prompt: 'Purely instrumental 76 BPM D Dorian orchestral score.',
          },
          {
            title: 'Exploration Cue',
            src: './tracks/02-exploration-cue.wav',
            context: 'Field',
            tag: 'Ambient',
            bpm: '104 BPM',
            key: 'E Dorian',
          },
        ],
      },
      innerMarkdown: '',
      content,
      innerHTML: '',
      docId: 'Docs/audio/playlist',
      pageId: 'Docs/audio/playlist',
      key: '0',
      depth: 0,
      signal: abort.signal,
      renderContent: () => document.createElement('div'),
      teardown: () => {},
      reportError: () => {},
      guard: fn => fn as (...args: unknown[]) => void,
      update: async () => {},
    }) as HTMLElement;

    expect(node.tagName).toBe('SECTION');
    expect(node.classList.contains('wd-mp')).toBe(true);
    expect(node.querySelector('canvas.wd-mp-canvas')).not.toBeNull();
    expect(node.querySelectorAll('.wd-mp-row-btn')).toHaveLength(2);
    expect(node.querySelector('.wd-mp-track-title')?.textContent).toBe('Opening Theme');
    expect(node.querySelector('.wd-mp-dl')?.textContent).toBe('OGG');
    expect(node.querySelector('pre.wd-mp-prompt')?.textContent).toContain('76 BPM D Dorian');

    // Enforce strict style-src 'self' compliance: zero inline style="" attributes anywhere
    expect(node.querySelectorAll('[style]')).toHaveLength(0);
    expect(node.hasAttribute('style')).toBe(false);

    // Cycle Loop button: All -> Track -> Off -> All
    const buttons = [...node.querySelectorAll<HTMLButtonElement>('.wd-mp-transport button')];
    const loopBtn = buttons.find(b => b.textContent?.startsWith('Loop:'))!;
    expect(loopBtn.textContent).toBe('Loop: All');
    loopBtn.click();
    expect(loopBtn.textContent).toBe('Loop: Track');
    loopBtn.click();
    expect(loopBtn.textContent).toBe('Loop: Off');

    // Toggle Mute button
    const muteBtn = [...node.querySelectorAll<HTMLButtonElement>('.wd-mp-right-ctrls button')][0];
    expect(muteBtn.textContent).toBe('Audio');
    muteBtn.click();
    expect(muteBtn.textContent).toBe('Muted');

    expect(() => def?.destroy?.({ host } as never)).not.toThrow();
  });

  it('parses and renders a multi-track Markdown widget page end-to-end', () => {
    const tracks = Array.from({ length: 4 }, (_, i) => ({
      title: `Track ${i + 1}`,
      src: `./tracks/0${i + 1}-sample.mp3`,
      bpm: `${80 + i * 10} BPM`,
    }));
    const raw = [
      '<!--meta { "title": "Audio playlist showcase" } -->',
      '# Audio playlist showcase',
      `<!--meta start ${JSON.stringify({ widget: 'music-player', title: 'Showcase Reel', tracks })}-->`,
      'Audition tracks inline.',
      '<!--meta end {"widget": "music-player"}-->',
    ].join('\n');

    const { meta, body } = splitMeta(raw);
    expect(meta.title).toBe('Audio playlist showcase');

    const blocks = scanMetaBlocks(body);
    expect(blocks).toHaveLength(1);
    expect(blocks[0].error).toBeUndefined();
    expect(blocks[0].options.widget).toBe('music-player');

    const harness = widgetHarness(body, 'Docs/audio/playlist');
    const deck = harness.root.querySelector('section.wd-mp');
    expect(deck).not.toBeNull();
    expect(deck?.querySelectorAll('.wd-mp-row-btn')).toHaveLength(4);
    expect(deck?.querySelectorAll('[style]')).toHaveLength(0);
    harness.destroy();
  });
});
