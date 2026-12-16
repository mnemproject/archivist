/*
 * job.js — a job page of the residents portal (R5b).
 *
 * The page carries what it needs in data attributes on #job (written by the server, escaped): the job id, the
 * mode (edit | review | view), whether opening it starts the work, the round the next hand-in takes, and the two
 * subtitle tracks (same-origin URLs on this portal, which reads them through the concierge's hands). It mounts the
 * R5 review screen (subtitle_review.js) and talks only to this portal's own /jobs/<id>/… routes with fetch — the
 * portal adds who is acting from the session; nothing here names a person.
 *
 *   edit:   the screen is editable; Save uploads each track (POST …/files), then Submit hands them in by the CIDs
 *           the hands gave (POST …/submit).
 *   review: read-only; approve / ask for changes / return with per-line notes (POST …/review).
 *   view:   read-only.
 *
 * Text reaches the page through textContent only.
 */
(function () {
  'use strict';

  var root = document.getElementById('job');
  if (!root || !window.SubtitleReview) return;
  var jobId = root.dataset.jobId;
  var mode = root.dataset.mode;
  var tracks;
  try { tracks = JSON.parse(root.dataset.tracks || '[]'); } catch (e) { tracks = []; }
  var base = '/jobs/' + encodeURIComponent(jobId);
  var status = document.getElementById('job-status');

  function say(text, bad) {
    if (!status) return;
    status.textContent = text;
    status.className = bad ? 'warn' : 'muted';
  }

  function post(path, body) {
    return fetch(base + path, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      body: JSON.stringify(body),
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || j.detail || ('the portal answered ' + r.status));
        return j;
      });
    });
  }

  // unclear lines before any edit, counted from the files as loaded (the submission's `unclear_before`)
  var before = { unclear: 0, cues: 0 };
  function countBefore() {
    var I = window.SubtitleReview._internals;
    return Promise.all(tracks.map(function (t) {
      return fetch(t.url, { credentials: 'same-origin' }).then(function (r) { return r.ok ? r.text() : ''; });
    })).then(function (texts) {
      texts.forEach(function (txt) {
        var p = I.parseVtt(txt);
        if (p.ok) {
          before.unclear += I.countUnclear(p.cues.map(function (c) { return c.text; }));
          before.cues = Math.max(before.cues, p.cues.length);
        }
      });
    });
  }

  var saved = null;            // {files: [...], counts} from the last successful Save
  var submitForm = document.getElementById('submit-form');

  function onSave(result) {
    var byLang = {};
    tracks.forEach(function (t) { byLang[t.lang] = t; });
    var files = [];
    var chain = Promise.resolve();
    result.tracks.forEach(function (tr) {
      var t = byLang[tr.lang];
      chain = chain.then(function () {
        return post('/files', { name: t.name, vtt: tr.vtt }).then(function (got) {
          files.push({ name: got.name, lang: tr.lang, cid: got.cid, cues: tr.cues, unclear: tr.unclear });
        });
      });
    });
    return chain.then(function () {
      var after = files.reduce(function (a, f) { return a + f.unclear; }, 0);
      var cues = files.reduce(function (a, f) { return Math.max(a, f.cues); }, 0);
      saved = { files: files, counts: { cues: cues, unclear_before: before.unclear, unclear_after: after } };
      if (submitForm) submitForm.hidden = false;
      say('Saved for round ' + root.dataset.round + '. Submit when you are done.');
    });
  }

  if (submitForm) {
    submitForm.addEventListener('submit', function (ev) {
      ev.preventDefault();
      if (!saved) { say('Save your work first.', true); return; }
      var btn = submitForm.querySelector('button');
      btn.disabled = true;
      post('/submit', { files: saved.files, counts: saved.counts, notes: submitForm.elements.notes.value })
        .then(function () { say('Submitted. The reviewers have been told.'); window.location.reload(); },
              function (e) { say('Not submitted: ' + e.message, true); btn.disabled = false; });
    });
  }

  var reviewForm = document.getElementById('review-form');
  if (reviewForm) {
    reviewForm.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var verdict = ev.submitter && ev.submitter.value;
      var english = tracks.filter(function (t) { return t.role === 'english'; })[0];
      var comments = [];
      reviewForm.elements.line_comments.value.split('\n').forEach(function (line) {
        var m = /^\s*(\d+)\s*[:.)-]\s*(.+)$/.exec(line);
        if (m) comments.push({ cue: Number(m[1]) - 1, lang: english ? english.lang : 'en', comment: m[2].trim() });
      });
      post('/review', { submission: Number(root.dataset.round), verdict: verdict,
                        notes: reviewForm.elements.notes.value, line_comments: comments })
        .then(function () { say('Your review is in.'); window.location.reload(); },
              function (e) { say('Not sent: ' + e.message, true); });
    });
  }

  function mount() {
    window.SubtitleReview.mount(document.getElementById('review'), {
      tracks: tracks,
      readOnly: mode !== 'edit',
      onSave: mode === 'edit' ? onSave : undefined,
    });
  }

  var ready = mode === 'edit' ? countBefore() : Promise.resolve();
  if (root.dataset.start === '1') {
    // an assignee opening a job that is `assigned` begins it: assigned → in_progress
    ready = ready.then(function () {
      return post('/start', {}).then(function () { say('Started.'); }, function (e) { say(e.message, true); });
    });
  }
  ready.then(mount, mount);
})();
