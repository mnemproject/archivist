/*
 * subtitle_review.js — the subtitle review screen (residents R5).
 *
 * One self-contained component: no build step, no framework, no network access of its own beyond
 * fetching the two same-origin .vtt files the host page names. Served by the residents portal and,
 * through the vendored archivist, by the reading room.
 *
 *   window.SubtitleReview.mount(rootEl, {
 *     videoUrl,                                   // same-origin; optional
 *     tracks: [{lang, label, url, role: 'spoken'|'english'}],
 *     readOnly,                                   // optional
 *     reviewed,                                   // optional: cue indices already marked reviewed
 *     suggest(cue) -> Promise<string>,            // optional "ask Claude"; never saves by itself
 *     onSave(result),                             // {tracks:[{lang, vtt, cues, unclear}], reviewed, changed}
 *   })
 *
 * The rules it keeps: timings never change and the cue count never changes (the model holds only
 * text, per cue, per language); a line may not contain a blank line or the cue arrow; every piece of
 * cue text reaches the page through textContent / value, never as markup.
 *
 * The pure logic is on window.SubtitleReview._internals and, under node, module.exports, so it can
 * be tested without a browser.
 */
(function (global) {
  'use strict';

  var UNCLEAR = '[unclear]';
  var ARROW = '-->';
  var STAMP = '(?:\\d+:)?\\d{2}:\\d{2}\\.\\d{3}';
  var TIMING_RE = new RegExp('^(' + STAMP + ')[ \\t]+' + ARROW + '[ \\t]+(' + STAMP + ')(?:[ \\t]+(.*))?$');

  // ---------------------------------------------------------------- pure logic

  function stampMs(s) {
    var parts = s.split(':');
    var secs = parts.pop();
    var mins = parts.pop();
    var hours = parts.length ? parts.pop() : '0';
    var sm = secs.split('.');
    return ((Number(hours) * 60 + Number(mins)) * 60 + Number(sm[0])) * 1000 + Number(sm[1]);
  }

  function isBlank(line) {
    return /^[ \t]*$/.test(line);
  }

  function startsWithWord(line, word) {
    return line === word || line.indexOf(word + ' ') === 0 || line.indexOf(word + '\t') === 0;
  }

  /**
   * Parse WebVTT text into {ok, header, preamble, cues, error}. Each cue is
   * {index, id, timing, start, end, startMs, endMs, text}; `timing` is the timing line exactly as
   * written, so serialising gives it back byte for byte. CRLF and CR line endings are tolerated; a
   * leading BOM is dropped.
   *
   * A block that starts with NOTE, STYLE or REGION and holds no timing line is not a cue: NOTE
   * comments are dropped; STYLE and REGION blocks that come before the first cue are kept verbatim in
   * `preamble` and written back after the header (after a cue they are ignored by WebVTT parsers, so
   * they are dropped). A block that starts with one of those words but DOES hold a timing line is a
   * cue whose id is that line.
   */
  function parseVtt(text) {
    if (typeof text !== 'string') return { ok: false, error: 'not text' };
    var src = text.replace(/^\uFEFF/, '').replace(/\r\n?/g, '\n');
    var lines = src.split('\n');
    var blocks = [];
    var cur = null;
    for (var i = 0; i < lines.length; i++) {
      if (isBlank(lines[i])) {
        if (cur) { blocks.push(cur); cur = null; }
      } else {
        (cur = cur || []).push(lines[i]);
      }
    }
    if (cur) blocks.push(cur);
    if (!blocks.length || !/^WEBVTT(?:[ \t].*)?$/.test(blocks[0][0])) {
      return { ok: false, error: 'not a WebVTT file (no WEBVTT header)' };
    }
    var header = blocks[0];
    for (var h = 1; h < header.length; h++) {
      if (header[h].indexOf(ARROW) !== -1) {
        return { ok: false, error: 'the header runs into a cue (missing blank line)' };
      }
    }
    var cues = [];
    var preamble = [];
    for (var b = 1; b < blocks.length; b++) {
      var blk = blocks[b];
      var first = blk[0];
      var timed = blk.some(function (line) { return line.indexOf(ARROW) !== -1; });
      if (!timed && startsWithWord(first, 'NOTE')) continue;
      if (!timed && (startsWithWord(first, 'STYLE') || startsWithWord(first, 'REGION'))) {
        if (!cues.length) preamble.push(blk.join('\n'));
        continue;
      }
      var id = null;
      var t = 0;
      if (first.indexOf(ARROW) === -1) {
        id = first;
        t = 1;
      }
      var timing = blk[t];
      var m = timing === undefined ? null : TIMING_RE.exec(timing);
      if (!m) {
        return { ok: false, error: 'block ' + (b + 1) + ' is not a cue (no timing line)' };
      }
      var body = blk.slice(t + 1);
      for (var k = 0; k < body.length; k++) {
        if (body[k].indexOf(ARROW) !== -1) {
          return { ok: false, error: 'cue ' + (cues.length + 1) + ' has a second timing line' };
        }
      }
      cues.push({
        index: cues.length,
        id: id,
        timing: timing,
        start: m[1],
        end: m[2],
        startMs: stampMs(m[1]),
        endMs: stampMs(m[2]),
        text: body.join('\n'),
      });
    }
    return { ok: true, header: header.slice(), preamble: preamble, cues: cues };
  }

  /**
   * Normalise and check one edited cue text. Returns {ok, text} or {ok: false, reason}.
   * Leading and trailing blank lines are dropped (a stray Enter at the end is not an error); a blank
   * line inside the text, the cue arrow, or an empty text are refused.
   */
  function validateEdit(text) {
    var t = String(text == null ? '' : text).replace(/\r\n?/g, '\n');
    t = t.replace(/^(?:[ \t]*\n)+/, '').replace(/(?:\n[ \t]*)+$/, '');
    if (isBlank(t)) return { ok: false, reason: 'a line cannot be empty — write ' + UNCLEAR + ' if you cannot make it out' };
    if (t.indexOf(ARROW) !== -1) return { ok: false, reason: 'a line cannot contain "' + ARROW + '"' };
    if (/\n[ \t]*\n/.test(t)) return { ok: false, reason: 'a line cannot contain a blank line' };
    return { ok: true, text: t };
  }

  /**
   * Serialise to WebVTT: the header, any STYLE / REGION blocks kept from before the first cue
   * (`preamble`, verbatim), then the cues separated by one blank line, each with its id (if it had
   * one), its timing line exactly as parsed, and its text. Throws if any text would break the file.
   * `texts`, when given, replaces the cue texts by index (the timings stay the parsed ones).
   */
  function serialiseVtt(cues, header, texts, preamble) {
    var head = (header && header.length ? header : ['WEBVTT']).join('\n');
    var pre = (preamble || []).map(function (blk) { return blk + '\n\n'; }).join('');
    var out = [];
    for (var i = 0; i < cues.length; i++) {
      var c = cues[i];
      var raw = texts ? texts[i] : c.text;
      var v = validateEdit(raw);
      if (!v.ok) {
        var err = new Error('cue ' + (i + 1) + ': ' + v.reason);
        err.index = i;
        throw err;
      }
      out.push((c.id != null ? c.id + '\n' : '') + c.timing + '\n' + v.text);
    }
    return head + '\n\n' + pre + out.join('\n\n') + '\n';
  }

  function hasUnclear(text) {
    return String(text).indexOf(UNCLEAR) !== -1;
  }

  /** The number of cues whose text contains [unclear]. Accepts cues or plain strings. */
  function countUnclear(cues) {
    var n = 0;
    for (var i = 0; i < cues.length; i++) {
      var c = cues[i];
      if (hasUnclear(typeof c === 'string' ? c : c.text)) n++;
    }
    return n;
  }

  /** Do two parsed tracks have the same number of cues with the same start and end? */
  function alignCheck(a, b) {
    if (a.length !== b.length) {
      return { ok: false, reason: 'the tracks have ' + a.length + ' and ' + b.length + ' lines' };
    }
    for (var i = 0; i < a.length; i++) {
      if (a[i].startMs !== b[i].startMs || a[i].endMs !== b[i].endMs) {
        return {
          ok: false,
          index: i,
          reason: 'line ' + (i + 1) + ' is timed ' + a[i].start + ' ' + ARROW + ' ' + a[i].end +
            ' in one track and ' + b[i].start + ' ' + ARROW + ' ' + b[i].end + ' in the other',
        };
      }
    }
    return { ok: true };
  }

  /**
   * Build the onSave payload. `tracks` is [{lang, header, preamble, cues, texts}] where `cues` are the
   * parsed originals and `texts` the current text per cue. Returns {ok: true, result} or
   * {ok: false, bad: [{index, track, lang, reason}]} (`track` is the position in `tracks`) — nothing
   * is saved while any line is refused.
   */
  function buildSaveResult(tracks, reviewed) {
    var bad = [];
    var changed = [];
    var outTracks = [];
    for (var t = 0; t < tracks.length; t++) {
      var tr = tracks[t];
      if (tr.texts.length !== tr.cues.length) throw new Error('the cue count cannot change');
      var clean = [];
      for (var i = 0; i < tr.cues.length; i++) {
        var v = validateEdit(tr.texts[i]);
        if (!v.ok) {
          bad.push({ index: i, track: t, lang: tr.lang, reason: v.reason });
          continue;
        }
        clean.push(v.text);
        if (v.text !== tr.cues[i].text) {
          changed.push({ index: i, lang: tr.lang, before: tr.cues[i].text, after: v.text });
        }
      }
      if (!bad.length) {
        outTracks.push({
          lang: tr.lang,
          vtt: serialiseVtt(tr.cues, tr.header, clean, tr.preamble),
          cues: tr.cues.length,
          unclear: countUnclear(clean),
        });
      }
    }
    if (bad.length) return { ok: false, bad: bad };
    changed.sort(function (x, y) { return x.index - y.index; });
    var rev = (reviewed || []).slice().sort(function (x, y) { return x - y; });
    return { ok: true, result: { tracks: outTracks, reviewed: rev, changed: changed } };
  }

  var internals = {
    parseVtt: parseVtt,
    serialiseVtt: serialiseVtt,
    countUnclear: countUnclear,
    alignCheck: alignCheck,
    validateEdit: validateEdit,
    buildSaveResult: buildSaveResult,
    hasUnclear: hasUnclear,
    stampMs: stampMs,
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = internals;
  if (!global || !global.document) return;

  // ---------------------------------------------------------------- the screen

  var doc = global.document;

  function el(tag, cls, text) {
    var e = doc.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function sameOrigin(url) {
    try {
      return new URL(url, global.location.href).origin === global.location.origin;
    } catch (e) {
      return false;
    }
  }

  function isTyping(target) {
    if (!target) return false;
    var tag = target.tagName;
    return tag === 'TEXTAREA' || tag === 'INPUT' || tag === 'SELECT' || target.isContentEditable;
  }

  function refuse(root, title, detail) {
    root.textContent = '';
    var box = el('div', 'sr-refusal');
    box.setAttribute('role', 'alert');
    box.appendChild(el('strong', null, title));
    if (detail) box.appendChild(el('p', null, detail));
    root.appendChild(box);
  }

  function fetchText(url) {
    return global.fetch(url, { credentials: 'same-origin' }).then(function (r) {
      if (!r.ok) throw new Error(url + ': ' + r.status);
      return r.text();
    });
  }

  function mount(root, opts) {
    opts = opts || {};
    root.classList.add('sr');
    root.textContent = '';
    root.appendChild(el('p', 'sr-note', 'Loading subtitles…'));

    var tracks = opts.tracks || [];
    var spoken = tracks.filter(function (t) { return t.role === 'spoken'; })[0];
    var english = tracks.filter(function (t) { return t.role === 'english'; })[0];
    if (!spoken || !english) {
      refuse(root, 'Nothing to review.', 'The review needs one spoken-language track and one English track.');
      return { destroy: function () {} };
    }
    var urls = [spoken.url, english.url].concat(opts.videoUrl ? [opts.videoUrl] : []);
    for (var u = 0; u < urls.length; u++) {
      if (!sameOrigin(urls[u])) {
        refuse(root, 'Refused.', 'The review screen only loads files from this site.');
        return { destroy: function () {} };
      }
    }

    var handle = { destroy: function () { destroyed = true; } };
    var destroyed = false;

    Promise.all([fetchText(spoken.url), fetchText(english.url)]).then(function (texts) {
      if (destroyed) return;
      var ps = parseVtt(texts[0]);
      var pe = parseVtt(texts[1]);
      if (!ps.ok || !pe.ok) {
        refuse(root, 'These subtitles cannot be reviewed here.',
          (!ps.ok ? spoken.label + ': ' + ps.error : english.label + ': ' + pe.error));
        return;
      }
      var al = alignCheck(ps.cues, pe.cues);
      if (!al.ok) {
        refuse(root, 'These subtitles cannot be reviewed here: the two tracks do not line up.', al.reason + '.');
        return;
      }
      var screen = build(root, opts, [
        { meta: spoken, parsed: ps },
        { meta: english, parsed: pe },
      ]);
      handle.destroy = function () { destroyed = true; screen.destroy(); };
      handle.result = screen.result;
    }).catch(function (e) {
      if (!destroyed) refuse(root, 'The subtitles could not be loaded.', String(e && e.message || e));
    });
    return handle;
  }

  function build(root, opts, two) {
    var readOnly = !!opts.readOnly;
    var cues = two[0].parsed.cues;            // timings: identical in both tracks (alignCheck)
    var n = cues.length;
    var langs = [two[0].meta, two[1].meta];
    var texts = [
      two[0].parsed.cues.map(function (c) { return c.text; }),
      two[1].parsed.cues.map(function (c) { return c.text; }),
    ];
    var reviewed = {};
    (opts.reviewed || []).forEach(function (i) { if (i >= 0 && i < n) reviewed[i] = true; });
    var bad = {};                               // "row:col" -> reason
    var cursor = -1;                            // the row the unclear walk is on
    var current = -1;                           // the row playback is on
    var rows = [];

    root.textContent = '';

    // -- the video, with the English track overlaid (built from the cues, so edits show live)
    var stage = el('div', 'sr-stage');
    var video = null;
    var vttCues = [];
    if (opts.videoUrl) {
      video = el('video', 'sr-video');
      video.controls = true;
      video.preload = 'metadata';
      video.setAttribute('playsinline', '');
      video.src = opts.videoUrl;
      stage.appendChild(video);
      if (typeof global.VTTCue === 'function' && video.addTextTrack) {
        var tt = video.addTextTrack('subtitles', langs[1].label || 'English', langs[1].lang || 'en');
        for (var c = 0; c < n; c++) {
          var vc = new global.VTTCue(cues[c].startMs / 1000, cues[c].endMs / 1000, texts[1][c]);
          tt.addCue(vc);
          vttCues.push(vc);
        }
        tt.mode = 'showing';
      }
    } else {
      stage.appendChild(el('p', 'sr-note', 'No video for this review — the lines can still be read and edited.'));
    }
    var top = el('div', 'sr-top');
    top.appendChild(stage);
    root.appendChild(top);

    // -- the bar: counts, the unclear walk, save
    var bar = el('div', 'sr-bar');
    var counts = el('span', 'sr-counts');
    counts.setAttribute('aria-live', 'polite');
    var prevBtn = el('button', 'sr-btn', '↑ previous unclear');
    prevBtn.type = 'button';
    prevBtn.title = 'k';
    var nextBtn = el('button', 'sr-btn', '↓ next unclear');
    nextBtn.type = 'button';
    nextBtn.title = 'j';
    bar.appendChild(counts);
    bar.appendChild(prevBtn);
    bar.appendChild(nextBtn);
    var saveBtn = null;
    if (!readOnly) {
      saveBtn = el('button', 'sr-btn sr-save', 'Save');
      saveBtn.type = 'button';
      bar.appendChild(saveBtn);
    }
    var status = el('span', 'sr-status');
    status.setAttribute('role', 'status');
    bar.appendChild(status);
    top.appendChild(bar);

    // -- the lines
    var list = el('div', 'sr-list');
    list.setAttribute('role', 'table');
    var head = el('div', 'sr-row sr-head');
    head.setAttribute('role', 'row');
    [langs[0].label || langs[0].lang, langs[1].label || langs[1].lang, 'timing', 'reviewed'].forEach(function (h) {
      var hc = el('span', 'sr-cell', h);
      hc.setAttribute('role', 'columnheader');
      head.appendChild(hc);
    });
    list.appendChild(head);

    function fit(area) {
      area.rows = Math.max(2, area.value.split('\n').length);
    }

    for (var i = 0; i < n; i++) {
      (function (i) {
        var row = el('div', 'sr-row');
        row.setAttribute('role', 'row');
        row.dataset.index = String(i);
        var boxes = [];
        for (var col = 0; col < 2; col++) {
          (function (col) {
            var cell = el('div', 'sr-cell sr-text');
            var area = el('textarea', 'sr-edit');
            area.value = texts[col][i];
            area.lang = langs[col].lang || '';
            area.spellcheck = col === 1;
            area.readOnly = readOnly;
            area.setAttribute('aria-label', (langs[col].label || langs[col].lang) + ', line ' + (i + 1));
            fit(area);
            area.addEventListener('input', function () {
              setText(i, col, area.value, false);
              fit(area);
            });
            area.addEventListener('focus', function () { row.dataset.target = String(col); });
            cell.appendChild(area);
            row.appendChild(cell);
            boxes.push(area);
          })(col);
        }
        var tcell = el('div', 'sr-cell sr-timing');
        var seek = el('button', 'sr-seek', cues[i].start + ' → ' + cues[i].end);
        seek.type = 'button';
        seek.title = 'play from here';
        seek.addEventListener('click', function () { seekTo(i, true); });
        tcell.appendChild(el('span', 'sr-num', '#' + (i + 1)));
        tcell.appendChild(seek);
        row.appendChild(tcell);

        var rcell = el('div', 'sr-cell sr-mark');
        var label = el('label', 'sr-check');
        var box = el('input');
        box.type = 'checkbox';
        box.checked = !!reviewed[i];
        box.disabled = readOnly;
        label.title = 'Editing either line clears this mark; tick it again once you have checked the edit.';
        box.addEventListener('change', function () {
          if (box.checked) reviewed[i] = true; else delete reviewed[i];
          row.classList.toggle('reviewed', box.checked);
          refresh();
        });
        label.appendChild(box);
        label.appendChild(el('span', null, 'reviewed'));
        rcell.appendChild(label);
        var ask = null;
        if (!readOnly && typeof opts.suggest === 'function') {
          ask = el('button', 'sr-btn sr-ask', 'ask Claude');
          ask.type = 'button';
          ask.addEventListener('click', function () { askClaude(i); });
          rcell.appendChild(ask);
        }
        row.appendChild(rcell);
        var why = el('div', 'sr-why');
        why.setAttribute('role', 'alert');
        row.appendChild(why);
        var sugg = el('div', 'sr-suggest');
        sugg.hidden = true;
        row.appendChild(sugg);

        row.addEventListener('click', function (ev) {
          var t = ev.target;
          if (t === row || t.classList.contains('sr-cell') || t.classList.contains('sr-num')) seekTo(i, false);
        });
        row.classList.toggle('reviewed', !!reviewed[i]);
        rows.push({ row: row, boxes: boxes, check: box, ask: ask, why: why, sugg: sugg });
        list.appendChild(row);
      })(i);
    }
    root.appendChild(list);

    // -- behaviour

    function unclearRows() {
      var out = [];
      for (var i = 0; i < n; i++) if (hasUnclear(texts[0][i]) || hasUnclear(texts[1][i])) out.push(i);
      return out;
    }

    function refresh() {
      var un = unclearRows();
      var nRev = Object.keys(reviewed).length;
      counts.textContent = n + ' lines · ' + un.length + ' unclear now (' +
        (langs[0].lang || langs[0].label) + ' ' + countUnclear(texts[0]) + ', ' +
        (langs[1].lang || langs[1].label) + ' ' + countUnclear(texts[1]) + ') · ' +
        nRev + ' reviewed';
      prevBtn.disabled = nextBtn.disabled = un.length === 0;
    }

    function setText(i, col, value, fromSuggestion) {
      var edited = texts[col][i] !== value;
      texts[col][i] = value;
      var r = rows[i];
      if (edited && reviewed[i]) {              // an edit undoes the review: the person re-ticks it
        delete reviewed[i];
        r.check.checked = false;
        r.row.classList.remove('reviewed');
      }
      if (fromSuggestion) { r.boxes[col].value = value; fit(r.boxes[col]); }
      var v = validateEdit(value);
      var key = i + ':' + col;
      if (v.ok) delete bad[key]; else bad[key] = v.reason;
      r.boxes[col].classList.toggle('bad', !v.ok);
      r.boxes[col].setAttribute('aria-invalid', v.ok ? 'false' : 'true');
      var reasons = [bad[i + ':0'], bad[i + ':1']].filter(Boolean);
      r.why.textContent = reasons.join(' · ');
      r.row.classList.toggle('bad', reasons.length > 0);
      r.row.classList.toggle('unclear', hasUnclear(texts[0][i]) || hasUnclear(texts[1][i]));
      if (col === 1 && vttCues[i]) vttCues[i].text = v.ok ? v.text : value.replace(/\n[ \t]*\n/g, '\n');
      refresh();
    }

    function seekTo(i, play) {
      if (!video) return;
      try {
        video.currentTime = cues[i].startMs / 1000 + 0.001;
        if (play) { var p = video.play(); if (p && p.catch) p.catch(function () {}); }
      } catch (e) { /* not loaded yet */ }
    }

    function scrollTo(i) {
      rows[i].row.style.scrollMarginTop = (top.offsetHeight + 8) + 'px';   // clear the sticky video
      if (rows[i].row.scrollIntoView) rows[i].row.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }

    function walk(step) {
      var un = unclearRows();
      if (!un.length) return;
      var from = cursor >= 0 ? cursor : (current >= 0 ? current : (step > 0 ? -1 : n));
      var to = -1;
      if (step > 0) {
        for (var a = 0; a < un.length; a++) if (un[a] > from) { to = un[a]; break; }
        if (to < 0) to = un[0];
      } else {
        for (var b = un.length - 1; b >= 0; b--) if (un[b] < from) { to = un[b]; break; }
        if (to < 0) to = un[un.length - 1];
      }
      if (cursor >= 0) rows[cursor].row.classList.remove('cursor');
      cursor = to;
      rows[to].row.classList.add('cursor');
      scrollTo(to);
      seekTo(to, false);
    }

    function onTime() {
      var t = video.currentTime * 1000;
      var at = -1;
      for (var i = 0; i < n; i++) {
        if (cues[i].startMs <= t && t < cues[i].endMs) { at = i; break; }
      }
      if (at === current) return;
      if (current >= 0) rows[current].row.classList.remove('current');
      current = at;
      if (at < 0) return;
      rows[at].row.classList.add('current');
      if (!isTyping(doc.activeElement)) scrollTo(at);   // never pull the page while someone types
    }

    function askClaude(i) {
      var r = rows[i];
      var col = r.row.dataset.target === '0' ? 0 : 1;
      r.ask.disabled = true;
      r.ask.textContent = 'asking…';
      var cue = {
        index: i, start: cues[i].start, end: cues[i].end,
        spoken: { lang: langs[0].lang, text: texts[0][i] },
        english: { lang: langs[1].lang, text: texts[1][i] },
        target: langs[col].lang,
      };
      Promise.resolve().then(function () { return opts.suggest(cue); }).then(function (answer) {
        showSuggestion(i, col, typeof answer === 'string' ? answer : '');
      }, function (e) {
        r.sugg.hidden = false;
        r.sugg.textContent = '';
        r.sugg.appendChild(el('span', 'sr-note', 'No suggestion: ' + String(e && e.message || e)));
      }).then(function () {
        r.ask.disabled = false;
        r.ask.textContent = 'ask Claude';
      });
    }

    // the answer goes into an edit box of its own; nothing changes until the person uses it, and
    // nothing is saved until they press Save
    function showSuggestion(i, col, answer) {
      var r = rows[i];
      r.sugg.textContent = '';
      r.sugg.hidden = false;
      r.sugg.appendChild(el('span', 'sr-note', 'Suggestion for ' + (langs[col].label || langs[col].lang) + ' — edit it, then use it or dismiss it:'));
      var area = el('textarea', 'sr-edit');
      area.value = answer;
      area.lang = langs[col].lang || '';
      fit(area);
      area.addEventListener('input', function () { fit(area); });
      var use = el('button', 'sr-btn', 'use this');
      use.type = 'button';
      var drop = el('button', 'sr-btn', 'dismiss');
      drop.type = 'button';
      use.addEventListener('click', function () {
        var v = validateEdit(area.value);
        if (!v.ok) { area.classList.add('bad'); r.why.textContent = v.reason; return; }
        setText(i, col, v.text, true);
        r.sugg.hidden = true;
        r.sugg.textContent = '';
        r.boxes[col].focus();
      });
      drop.addEventListener('click', function () { r.sugg.hidden = true; r.sugg.textContent = ''; });
      r.sugg.appendChild(area);
      r.sugg.appendChild(use);
      r.sugg.appendChild(drop);
    }

    function result() {
      return buildSaveResult([
        { lang: langs[0].lang, header: two[0].parsed.header, preamble: two[0].parsed.preamble,
          cues: two[0].parsed.cues, texts: texts[0] },
        { lang: langs[1].lang, header: two[1].parsed.header, preamble: two[1].parsed.preamble,
          cues: two[1].parsed.cues, texts: texts[1] },
      ], Object.keys(reviewed).map(Number));
    }

    function save() {
      var out = result();
      if (!out.ok) {
        out.bad.forEach(function (b) {
          setText(b.index, b.track, texts[b.track][b.index], false);   // marks the box and says why
        });
        status.textContent = 'Not saved: ' + out.bad.length + ' line' + (out.bad.length === 1 ? '' : 's') + ' to fix (marked).';
        status.className = 'sr-status failed';
        scrollTo(out.bad[0].index);
        return;
      }
      if (typeof opts.onSave !== 'function') return;
      status.textContent = 'Saving…';
      status.className = 'sr-status';
      saveBtn.disabled = true;
      Promise.resolve().then(function () { return opts.onSave(out.result); }).then(function () {
        status.textContent = 'Saved (' + out.result.changed.length + ' change' + (out.result.changed.length === 1 ? '' : 's') + ').';
        status.className = 'sr-status done';
      }, function (e) {
        status.textContent = 'Not saved: ' + String(e && e.message || e);
        status.className = 'sr-status failed';
      }).then(function () { saveBtn.disabled = false; });
    }

    function onKey(ev) {
      if (ev.defaultPrevented || ev.ctrlKey || ev.metaKey || ev.altKey) return;
      if (isTyping(ev.target) || !root.isConnected) return;
      if (ev.key === 'j') { ev.preventDefault(); walk(1); }
      else if (ev.key === 'k') { ev.preventDefault(); walk(-1); }
    }

    prevBtn.addEventListener('click', function () { walk(-1); });
    nextBtn.addEventListener('click', function () { walk(1); });
    if (saveBtn) saveBtn.addEventListener('click', save);
    if (video) video.addEventListener('timeupdate', onTime);
    doc.addEventListener('keydown', onKey);

    for (var k = 0; k < n; k++) {
      rows[k].row.classList.toggle('unclear', hasUnclear(texts[0][k]) || hasUnclear(texts[1][k]));
    }
    refresh();

    return {
      result: result,
      destroy: function () {
        doc.removeEventListener('keydown', onKey);
        if (video) { video.removeEventListener('timeupdate', onTime); video.pause(); }
        root.textContent = '';
      },
    };
  }

  global.SubtitleReview = { mount: mount, _internals: internals };
})(typeof window !== 'undefined' ? window : this);
