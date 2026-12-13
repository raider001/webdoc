<!--meta
{ "title": "Music & Stem Player", "description": "Optional Web Audio API widget plugin for auditioning gameplay soundtracks, seamless loops, waveforms, and generation prompts.", "assumes": ["Docs/features/widget-api"] }
-->

# Music & Stem Player

The `music-player` plugin adds an interactive, zero-dependency Web Audio API + HTMLAudio soundtrack and stem player for same-origin `.mp3`, `.ogg`, `.wav`, `.flac`, and `.m4a` tracks. It works offline under WebDocs' strict same-origin Content-Security-Policy without external scripts.

## Enable the plugin

Add `"music-player"` to `plugins` in `config.json`:

```json
{
  "plugins": ["mermaid", "model-viewer", "music-player"]
}
```

## Basic usage

Place audio files under your document folder and wrap an optional caption in a `music-player` widget block:

```markdown
<!--meta start {
  "widget": "music-player",
  "title": "Gameplay Soundtrack",
  "subtitle": "48 kHz Stereo · Seamless Loop",
  "loop": "one",
  "tracks": [
    {
      "title": "Orbital Charter",
      "src": "./tracks/01-orbital-charter.mp3",
      "context": "Front-End & Match Lobby",
      "bpm": "90 BPM",
      "key": "D Minor",
      "description": "Dark orchestral command score."
    }
  ]
}-->
Select any track to scrub its waveform and verify loop turnaround.
<!--meta end {"widget": "music-player"}-->
```

## Options

| Option | Type | Default | Meaning |
| --- | --- | --- | --- |
| `title` | string | `"Audio Playlist"` | Deck heading shown at the top of the player. |
| `subtitle` | string | `""` | Optional secondary badge line under the heading (hidden when empty). |
| `loop` | string | `"all"` | Initial loop mode: `"one"` (repeat current track seamlessly), `"all"` (cycle playlist), or `"off"`. |
| `src` | string | — | Single-track shorthand path relative to the document (or `/docs/...`). |
| `tracks` | array | — | Playlist array of track objects (`title`, `src`, `context`, `artist`/`tag`/`faction`, `bpm`, `key`, `duration`, `description`, `prompt`). |
