/*
 * thread.js — a job's thread on the residents portal (R5d).
 *
 * Reads the replies from this portal's own GET /jobs/<id>/thread (newest last) and draws them with textContent and
 * DOM nodes only — a reply's text is never parsed as HTML. A picture shows as its thumbnail
 * (/jobs/<id>/thread/files/<cid>?thumb=1); tapping it opens the whole picture. An assignee or a reviewer gets the
 * form: a text box (Enter sends, Shift+Enter starts a new line; the phone keyboard shows "send") and a picture
 * picker (`accept="image/*" multiple`, so a phone offers its camera). Sending POSTs the form to this portal, with a
 * reply id chosen once per reply, so a retry after a dropped answer files nothing twice. A reply the hands have
 * written but the book does not show yet comes back `pending`: the thread is read again shortly, never shown as
 * missing. Nothing here names a person; the portal adds who is acting from the session.
 */
(function () {
  'use strict';

  var root = document.getElementById('thread');
  if (!root) return;
  var base = '/jobs/' + encodeURIComponent(root.dataset.jobId);
  var list = document.getElementById('thread-replies');
  var status = document.getElementById('thread-status');
  var form = document.getElementById('thread-form');
  var MAX_PICTURES = 10;
  var PICTURE_MAX = 15 * 1024 * 1024;
  var REPLY_MAX = 22 * 1024 * 1024;
  var retries = 0;

  function say(text, bad) {
    status.textContent = text;
    status.className = bad ? 'warn' : 'muted';
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function uuid() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    var b = new Uint8Array(16);
    crypto.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    var h = Array.prototype.map.call(b, function (x) { return (x + 256).toString(16).slice(1); }).join('');
    return h.slice(0, 8) + '-' + h.slice(8, 12) + '-' + h.slice(12, 16) + '-' + h.slice(16, 20) + '-' + h.slice(20);
  }

  function when(iso) {
    var d = new Date(iso);
    return isNaN(d.getTime()) ? '' : d.toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });
  }

  function who(r) {
    if (r.mine) return 'You';
    return r.role === 'reviewer' ? 'A reviewer' : (r.role === 'assignee' ? 'The assignee' : 'Someone on the job');
  }

  function draw(r) {
    var li = el('li');
    li.id = 'reply-' + r.reply_id;
    var head = el('p', 'reply-who');
    head.appendChild(el('span', r.mine ? 'mine' : '', who(r)));
    head.appendChild(document.createTextNode(' · ' + when(r.created_at)));
    li.appendChild(head);
    if (r.pending) {
      li.appendChild(el('p', 'muted', 'Still arriving…'));
      return li;
    }
    if (r.failed) {
      li.appendChild(el('p', 'warn', 'Not sent — please send it again.'));
      return li;
    }
    if (r.unreadable) {
      li.appendChild(el('p', 'warn', 'This reply cannot be read.'));
      return li;
    }
    if (r.text) li.appendChild(el('p', 'reply-text', r.text));
    if (r.pictures && r.pictures.length) {
      var pics = el('div', 'pics');
      r.pictures.forEach(function (p, i) {
        var a = el('a');
        a.href = base + '/thread/files/' + encodeURIComponent(p.cid);
        a.target = '_blank';
        a.rel = 'noopener';
        var img = el('img');
        img.src = base + '/thread/files/' + encodeURIComponent(p.cid) + '?thumb=1';
        img.alt = 'Picture ' + (i + 1) + ' of ' + r.pictures.length;
        img.loading = 'lazy';
        if (p.thumb && p.thumb.width) { img.width = p.thumb.width; img.height = p.thumb.height; }
        a.appendChild(img);
        pics.appendChild(a);
      });
      li.appendChild(pics);
    }
    return li;
  }

  function load() {
    return fetch(base + '/thread', { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (!r.ok) throw new Error(j.error || j.detail || ('the portal answered ' + r.status));
          return j;
        });
      })
      .then(function (j) {
        list.textContent = '';
        j.replies.forEach(function (r) { list.appendChild(draw(r)); });
        var pending = j.replies.some(function (r) { return r.pending; });
        if (!j.replies.length) say('No replies yet. Ask a question, or add a picture of what you see.');
        else if (j.older) say('Showing the latest ' + j.replies.length + ' of ' + j.total + ' replies.');
        else if (status.textContent === 'Loading the thread…') say('');
        if (pending && retries < 6) { retries += 1; setTimeout(load, 1500); }
      }, function (e) { say('The thread cannot be read just now: ' + e.message, true); });
  }

  if (form) {
    var text = form.elements.text;
    var picker = form.elements.pictures;
    var chosen = document.getElementById('thread-chosen');
    var button = form.querySelector('button');
    var replyId = null;                       // one id per reply: a resend of the same reply files nothing twice

    var check = function () {
      var files = Array.prototype.slice.call(picker.files || []);
      var total = files.reduce(function (a, f) { return a + f.size; }, 0);
      if (files.length > MAX_PICTURES) return 'Choose at most ' + MAX_PICTURES + ' pictures for one reply.';
      if (files.some(function (f) { return f.size > PICTURE_MAX; })) return 'A picture is at most 15 MB.';
      if (total > REPLY_MAX) return 'These pictures are too large to send together; send some in another reply.';
      return '';
    };

    picker.addEventListener('change', function () {
      replyId = null;
      var n = (picker.files || []).length;
      var bad = check();
      chosen.textContent = bad || (n ? n + (n === 1 ? ' picture' : ' pictures') + ' ready to send.' : '');
      chosen.className = bad ? 'warn' : 'muted';
    });
    text.addEventListener('input', function () { replyId = null; });
    text.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
        ev.preventDefault();
        if (form.requestSubmit) form.requestSubmit(); else button.click();
      }
    });

    var sending = false;                      // one send at a time: a second Enter or tap waits for the answer
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      if (sending) return;
      var bad = check();
      if (bad) { say(bad, true); return; }
      if (!text.value.trim() && !(picker.files || []).length) { say('Write something, or add a picture.', true); return; }
      replyId = replyId || uuid();
      var body = new FormData();
      body.append('reply_id', replyId);
      body.append('text', text.value);
      Array.prototype.forEach.call(picker.files || [], function (f) { body.append('pictures', f, f.name); });
      sending = true;
      button.disabled = true;
      say('Sending…');
      fetch(base + '/thread', { method: 'POST', credentials: 'same-origin', body: body,
                                headers: { 'Accept': 'application/json' } })
        .then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (j) {
            if (!r.ok) throw new Error(j.error || j.detail || ('the portal answered ' + r.status));
            return j;
          });
        })
        .then(function () {
          form.reset();
          chosen.textContent = '';
          replyId = null;
          retries = 0;
          say('Sent.');
          return load();
        }, function (e) { say('Not sent: ' + e.message, true); })
        .then(function () { sending = false; button.disabled = false; });
    });
  }

  load();
})();
