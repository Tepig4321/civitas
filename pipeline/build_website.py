"""
build_website.py - turns the finished Civitas page and data into a website you can upload to Cloudflare.

It does not rebuild any election data. It reads what build_all.py already made (ElectionCordCivitas.html and the data folder)
and writes everything the website needs into the NewWebsite folder:

  NewWebsite/site/index.html        the whole app as ONE html file (upload to Cloudflare Pages)
  NewWebsite/data/<STATE>.<id>.pack ONE file per state (all of that state's data folder packed together)
  NewWebsite/data/<STATE>.index.json   a small table of contents for that state's pack (tells the page where each file sits)
  NewWebsite/setup/worker.js        the accounts and map-sharing server (paste into a Cloudflare Worker)
  NewWebsite/setup/schema.sql       the account database layout (paste into a Cloudflare D1 console)
  NewWebsite/setup/cors.json        the CORS rule for the data bucket
  NewWebsite/setup/UPLOAD-INSTRUCTIONS.txt   step-by-step upload instructions with your domain filled in

Usage (from the Python folder):

  python build_website.py --domain yourdomain.com

  --domain    the website's address (required). The page is served at https://yourdomain.com, the data at
              https://data.yourdomain.com and the accounts server at https://api.yourdomain.com
  --data-host / --api-host    use other host names instead of data.<domain> / api.<domain>
  --from-email ADDRESS        send the account e-mails from this address (default no-reply@<domain>)
  --extra-origin URL          also let this origin use the accounts server and the data (repeatable)
  --only GA,FL-BG             pack only these states (the page and setup files are always rewritten)
  --no-packs                  skip packing the state data (page and setup files only)

Run build_all.py first so that ElectionCordCivitas.html is current (the page it writes lists every state that has data).
A state's pack is only rewritten when something in that state's data folder changed.
"""
import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CIVITAS_DIR = os.path.dirname(HERE)
PAGE_PATH = os.path.join(CIVITAS_DIR, "ElectionCordCivitas.html")
FAVICON_PATH = os.path.join(CIVITAS_DIR, "favicon.jpg")
DATA_DIR = os.path.join(CIVITAS_DIR, "data")
OUT_DIR = os.path.join(CIVITAS_DIR, "NewWebsite")
SITE_OUT = os.path.join(OUT_DIR, "site")
DATA_OUT = os.path.join(OUT_DIR, "data")
SETUP_OUT = os.path.join(OUT_DIR, "setup")
BUILD_INFO = os.path.join(OUT_DIR, ".build_info.json")

PACK_FORMAT = 1
SKIP_FILES = {"build_state.json"}   # build bookkeeping the page never reads
DATA_BUCKET = "civitas-data"        # the public bucket (the packs); the instructions use these names
MAPS_BUCKET = "civitas-maps"        # the private bucket the accounts server keeps saved maps in


# ============================================================================
# The data shim
# Runs in the page and in its block workers: a request for data/<STATE>/<file> becomes one range request into that state's pack.
# ============================================================================
SHIM_JS = r'''
(function () {
  if (self.__civPackShim) return;
  self.__civPackShim = true;
  var DATA_BASE = __DATA_BASE__;
  var KEYS = __KEYS__;
  var nativeFetch = self.fetch.bind(self);
  var has = Object.prototype.hasOwnProperty;
  var indexes = {};

  function getIndex(key) {
    if (!indexes[key]) {
      indexes[key] = nativeFetch(DATA_BASE + key + '.index.json', { cache: 'no-cache' }).then(function (r) {
        if (!r.ok) throw new Error('Could not load the ' + key + ' data index (HTTP ' + r.status + ').');
        return r.json();
      }).then(function (ix) {
        ix.packUrl = DATA_BASE + ix.pack;
        return ix;
      });
      indexes[key].catch(function () { delete indexes[key]; });
    }
    return indexes[key];
  }

  function gunzip(buf) {
    return new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer();
  }

  self.fetch = function (input, init) {
    var raw = typeof input === 'string' ? input : ((input && input.url) || '');
    var m = /(?:^|\/)data\/([A-Za-z0-9_-]+)\/([^?#]+)/.exec(raw);
    if (!m || !has.call(KEYS, m[1])) return nativeFetch(input, init);
    var key = m[1], path;
    try { path = decodeURIComponent(m[2]); } catch (err) { path = m[2]; }
    return getIndex(key).then(function (ix) {
      if (!has.call(ix.files, path)) return new Response('Not found', { status: 404 });
      var e = ix.files[path], off = e[0], len = e[1], enc = e[2];
      if (len === 0) return new Response(new Uint8Array(0), { status: 200 });
      return nativeFetch(ix.packUrl, { headers: { Range: 'bytes=' + off + '-' + (off + len - 1) } }).then(function (r) {
        if (r.status === 200) {
          if (r.body && r.body.cancel) r.body.cancel();
          throw new Error('The data host did not honour a range request, so the ' + key + ' data cannot be read.');
        }
        if (r.status !== 206) return new Response(null, { status: r.status });
        return r.arrayBuffer().then(function (buf) {
          if (buf.byteLength !== len) throw new TypeError('The ' + key + ' data download was cut short.');
          return enc === 1 ? gunzip(buf) : buf;
        }).then(function (body) {
          return new Response(body, { status: 200 });
        });
      });
    });
  };
})();
'''


# ============================================================================
# Accounts: page pieces
# Style, login window and the code that saves maps to the account, loads shared maps and draws the login bar.
# ============================================================================
ACCOUNT_CSS = r'''
#account-bar {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 12px;
  min-height: 30px;
  margin: -36px 0 18px;
  font-size: 0.8rem;
  color: var(--text-dim);
}
#account-bar .account-email { color: var(--text); font-weight: 600; }
#account-bar button, .account-links button {
  background: transparent;
  border: none;
  color: var(--text-dim);
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.74rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  cursor: pointer;
  padding: 4px 6px;
}
#account-bar button:hover, .account-links button:hover { color: var(--text); }
#account-bar .account-login-btn {
  border: 1px solid var(--border);
  border-radius: 6px;
  color: var(--text);
  padding: 6px 12px;
}
#account-modal {
  position: fixed;
  inset: 0;
  z-index: 60;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(10, 12, 16, 0.6);
}
#account-modal[hidden] { display: none; }
.account-card {
  position: relative;
  width: min(380px, calc(100vw - 32px));
  background: #1e1f24;
  color: #ffffff;
  border-radius: 12px;
  padding: 26px 24px 20px;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.4);
  font-family: "IBM Plex Sans", sans-serif;
}
.account-card h2 { margin: 0 0 16px; font-size: 1.1rem; }
#account-close {
  position: absolute;
  top: 8px;
  right: 12px;
  background: transparent;
  border: none;
  color: rgba(255, 255, 255, 0.6);
  font-size: 1.5rem;
  cursor: pointer;
}
.account-card input[type="text"], .account-card input[type="email"], .account-card input[type="password"] {
  width: 100%;
  box-sizing: border-box;
  margin-bottom: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 6px;
  color: #ffffff;
  font-family: "IBM Plex Sans", sans-serif;
  font-size: 0.9rem;
  padding: 9px 10px;
}
.account-card input[hidden] { display: none; }
#account-msg { min-height: 1.2em; margin-bottom: 10px; font-size: 0.8rem; color: rgba(255, 255, 255, 0.75); line-height: 1.4; }
#account-msg.error { color: #ff8a8a; }
.account-links { display: flex; flex-wrap: wrap; gap: 4px 10px; margin-top: 12px; }
.account-links button { color: rgba(255, 255, 255, 0.6); }
.account-links button:hover { color: #ffffff; }
.account-links button[hidden] { display: none; }
'''

ACCOUNT_HTML = r'''
<div id="account-modal" hidden>
  <div class="account-card" role="dialog" aria-modal="true" aria-labelledby="account-title">
    <button id="account-close" type="button" aria-label="Close">&times;</button>
    <h2 id="account-title">Log in</h2>
    <form id="account-form">
      <input type="email" id="account-email" placeholder="E-mail" autocomplete="email" maxlength="254" spellcheck="false" autocapitalize="off">
      <input type="password" id="account-password" placeholder="Password" autocomplete="current-password" maxlength="200">
      <div id="account-msg" role="status"></div>
      <button type="submit" class="home-primary-btn" id="account-submit">Log in</button>
    </form>
    <div class="account-links">
      <button type="button" id="account-switch">Create an account</button>
      <button type="button" id="account-forgot">Forgot password?</button>
      <button type="button" id="account-resend" hidden>Resend confirmation e-mail</button>
    </div>
    <p class="account-note">Maps you save while logged in are kept in your account. They are private until you press Make public, which gives you a link anyone can open to view the map. Only you can change a map. Your e-mail is used only for confirmation and password reset.</p>
  </div>
</div>

'''

ACCOUNT_JS = r'''
  // ============================================================================
  // Accounts and cloud saves
  // Logs people in, saves their maps to their account (kept by the accounts server) and opens maps shared by number.
  // ============================================================================
  var CLOUD_API = __API_BASE__;
  var cloudUser = null;
  var cloudQueue = Promise.resolve();
  var accountMode = 'login';
  var accountResetToken = null;
  var accountBar = document.getElementById('account-bar');
  var accountModal = document.getElementById('account-modal');
  var accountForm = document.getElementById('account-form');
  var accountTitle = document.getElementById('account-title');
  var accountEmail = document.getElementById('account-email');
  var accountPassword = document.getElementById('account-password');
  var accountMsg = document.getElementById('account-msg');
  var accountSubmit = document.getElementById('account-submit');
  var accountSwitch = document.getElementById('account-switch');
  var accountForgot = document.getElementById('account-forgot');
  var accountResend = document.getElementById('account-resend');

  function gzipText(text) {
    return new Response(new Blob([text]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer();
  }
  function gunzipToText(buf) {
    return new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
  }

  function cloudRequest(path, opts) {
    opts = opts || {};
    var headers = { 'X-Civitas': '1' };
    var body;
    if (opts.raw) { body = opts.raw; headers['Content-Type'] = 'application/octet-stream'; }
    else if (opts.body !== undefined) { body = JSON.stringify(opts.body); headers['Content-Type'] = 'application/json'; }
    if (opts.headers) Object.keys(opts.headers).forEach(function(k) { headers[k] = opts.headers[k]; });
    return fetch(CLOUD_API + path, {
      method: opts.method || 'GET',
      credentials: 'include',
      cache: 'no-store',
      headers: headers,
      body: body
    }).then(function(r) {
      if (r.ok) return r;
      return r.json().catch(function() { return {}; }).then(function(j) {
        var e = new Error(j.message || 'Something went wrong. Please try again.');
        e.code = j.code;
        e.status = r.status;
        throw e;
      });
    }, function() {
      throw new Error('Could not reach the accounts server. Check your connection and try again.');
    });
  }
  function cloudFetch(path, opts) {
    return cloudRequest(path, opts).then(function(r) { return r.json(); });
  }
  function cloudLostSession(err) {
    if (err && err.status === 401 && cloudUser) { cloudUser = null; renderAccountBar(); }
  }

  function cloudPush(name) {
    if (!cloudUser) return;
    cloudQueue = cloudQueue.then(function() {
      var payload = readSavedMaps()[name];
      if (!payload) return null;
      var out = Object.assign({}, payload);
      delete out.id;       // numbers and flags that only mean something on this computer or on the server
      delete out.sid;
      delete out.updated;
      delete out.pub;
      return gzipText(JSON.stringify(out)).then(function(bytes) {
        return cloudFetch('/maps/save', {
          method: 'POST',
          raw: bytes,
          headers: { 'X-Map-Name': encodeURIComponent(name), 'X-Map-State': payload.state || '', 'X-Map-Id': payload.sid ? String(payload.sid) : '' }
        });
      }).then(function(res) {
        var all = readSavedMaps();
        if (all[name]) {
          all[name].updated = res.updated;
          all[name].sid = res.id;
          writeSavedMaps(all);
          renderHomeSavedList();
          if (all[name].id === currentMapId && currentMapId !== null) {
            currentSid = res.id;
            location.hash = 'map=' + res.id;
          }
        }
      });
    }).catch(function(e) {
      cloudLostSession(e);
      if (window.console) console.warn('Cloud save failed:', e.message);
      alert('Saved on this device, but not to your account: ' + e.message);
    });
  }

  function cloudDelete(sid) {
    if (!cloudUser || !sid) return;
    cloudQueue = cloudQueue.then(function() {
      return cloudFetch('/maps/delete', { method: 'POST', body: { id: sid } });
    }).catch(function(e) {
      cloudLostSession(e);
      if (window.console) console.warn('Cloud delete failed:', e.message);
    });
  }

  function cloudSetPublic(sid, pub) {
    if (!cloudUser) { alert('Log in to change who can open this map.'); return; }
    if (pub && !confirm('Make this map public?\n\nAnyone who has its link (map number ' + sid + ') will be able to view it. Only you can change it.')) return;
    cloudQueue = cloudQueue.then(function() {
      return cloudFetch('/maps/visibility', { method: 'POST', body: { id: sid, public: pub } });
    }).then(function() {
      var all = readSavedMaps();
      Object.keys(all).forEach(function(n) { if (all[n].sid === sid) all[n].pub = pub; });
      writeSavedMaps(all);
      renderHomeSavedList();
    }).catch(function(e) {
      cloudLostSession(e);
      alert('Could not change the map: ' + e.message);
    });
  }

  function cloudLoad(id) {
    return cloudRequest('/maps/' + id).then(function(r) {
      var meta = {
        name: decodeURIComponent(r.headers.get('X-Map-Name') || '') || 'Shared map',
        mine: r.headers.get('X-Map-Mine') === '1',
        updated: parseInt(r.headers.get('X-Map-Updated'), 10) || 0
      };
      return r.arrayBuffer().then(gunzipToText).then(function(text) {
        meta.payload = JSON.parse(text);
        return meta;
      });
    });
  }

  function loadSharedMap(id) {
    cloudLoad(id).then(function(m) {
      var p = m.payload;
      p.sid = id;
      p.updated = m.updated;
      if (m.mine) p.id = allocateMapId(); else delete p.id;
      return applySavedPayload(m.name, p, { readOnly: !m.mine });
    }).catch(function(err) {
      location.hash = '';
      alert(err.status === 404 ? 'That map could not be found. It may have been deleted, or its owner may have made it private.' : 'Could not open that map: ' + err.message);
    });
  }

  function cloudPull() {
    return cloudFetch('/maps').then(function(res) {
      var local = readSavedMaps();
      var bySid = {};
      var onServer = {};
      var jobs = [];
      var flagsChanged = false;
      Object.keys(local).forEach(function(n) { if (local[n].sid) bySid[local[n].sid] = n; });
      res.maps.forEach(function(m) {
        onServer[m.id] = true;
        var ln = bySid[m.id];
        if (ln !== undefined && (local[ln].updated || 0) >= m.updated) {   // this computer already has the latest copy
          if (!!local[ln].pub !== !!m.public) { local[ln].pub = !!m.public; flagsChanged = true; }
          return;
        }
        jobs.push(m);
      });
      var removed = false;
      Object.keys(local).forEach(function(n) {
        if (local[n].sid && !onServer[local[n].sid]) { delete local[n]; removed = true; }   // deleted from the account elsewhere
      });
      if (removed || flagsChanged) { writeSavedMaps(local); renderHomeSavedList(); }
      var failed = 0;
      return jobs.reduce(function(chain, m) {
        return chain.then(function() {
          return cloudLoad(m.id).then(function(got) {
            var all = readSavedMaps();
            var old = null;
            Object.keys(all).forEach(function(n) { if (all[n].sid === m.id) old = n; });
            var p = got.payload;
            p.sid = m.id;
            p.updated = m.updated;
            p.pub = !!m.public;
            p.id = old !== null && typeof all[old].id === 'number' ? all[old].id : allocateMapId();
            if (old !== null) delete all[old];
            var name = got.name;
            for (var k = 2; all[name]; k++) name = got.name + ' (' + k + ')';   // a different map here already has that name
            all[name] = p;
            writeSavedMaps(all);
            renderHomeSavedList();
          });
        }).catch(function(e) { failed++; if (window.console) console.warn('Could not download map ' + m.id + ':', e.message); });
      }, Promise.resolve()).then(function() {
        if (failed) alert(failed + ' of your saved maps could not be downloaded to this computer. Log in again later to retry.');
      });
    }).catch(function(e) {
      cloudLostSession(e);
      if (window.console) console.warn('Cloud sync failed:', e.message);
    });
  }

  function dropSyncedMaps() {
    var all = readSavedMaps();
    Object.keys(all).forEach(function(n) { if (all[n].sid) delete all[n]; });
    try { writeSavedMaps(all); } catch (err) {}
    renderHomeSavedList();
  }

  function renderAccountBar() {
    accountBar.innerHTML = '';
    if (cloudUser) {
      var who = document.createElement('span');
      who.className = 'account-email';
      who.textContent = cloudUser;
      var out = document.createElement('button');
      out.type = 'button';
      out.textContent = 'Log out';
      out.addEventListener('click', accountLogout);
      var del = document.createElement('button');
      del.type = 'button';
      del.textContent = 'Delete account';
      del.addEventListener('click', function() { openAccountModal('delete'); });
      accountBar.appendChild(who);
      accountBar.appendChild(out);
      accountBar.appendChild(del);
    } else {
      var inBtn = document.createElement('button');
      inBtn.type = 'button';
      inBtn.className = 'account-login-btn';
      inBtn.textContent = 'Log in / Sign up';
      inBtn.addEventListener('click', function() { openAccountModal('login'); });
      accountBar.appendChild(inBtn);
    }
  }

  function setAccountMsg(text, isError) {
    accountMsg.textContent = text || '';
    accountMsg.classList.toggle('error', !!isError);
  }

  function openAccountModal(mode, message) {
    accountMode = mode;
    var isDelete = mode === 'delete';
    var isRegister = mode === 'register';
    var isForgot = mode === 'forgot';
    var isReset = mode === 'reset';
    var titles = { login: 'Log in', register: 'Create account', forgot: 'Reset your password', reset: 'Choose a new password', 'delete': 'Delete account' };
    var submits = { login: 'Log in', register: 'Sign up', forgot: 'Send reset link', reset: 'Save new password', 'delete': 'Delete my account' };
    accountTitle.textContent = titles[mode];
    accountSubmit.textContent = submits[mode];
    accountEmail.hidden = isDelete || isReset;
    accountPassword.hidden = isForgot;
    accountPassword.placeholder = isDelete ? 'Confirm your password' : (isReset ? 'New password (10+ characters)' : (isRegister ? 'Password (10+ characters)' : 'Password'));
    accountPassword.autocomplete = (isRegister || isReset) ? 'new-password' : 'current-password';
    accountSwitch.hidden = isDelete || isReset;
    accountSwitch.textContent = (isRegister || isForgot) ? 'Back to log in' : 'Create an account';
    accountForgot.hidden = mode !== 'login';
    accountResend.hidden = true;
    accountPassword.value = '';
    var defaults = {
      register: 'We will e-mail you a link to confirm your address.',
      forgot: 'Enter your e-mail address and we will send you a link to choose a new password.',
      'delete': 'This permanently deletes your account and every map saved in it. Links to those maps stop working.'
    };
    setAccountMsg(message || defaults[mode] || '', false);
    accountModal.hidden = false;
    (isDelete || isReset ? accountPassword : accountEmail).focus();
  }

  function closeAccountModal() {
    accountModal.hidden = true;
    accountPassword.value = '';
  }

  function acctStartSession(res, justLoggedIn) {
    cloudUser = res.email;
    renderAccountBar();
    if (justLoggedIn && mapReadOnly && currentSid) loadSharedMap(currentSid);   // the map being viewed may be this person's own
    return cloudPull();
  }

  function accountLogout() {
    if (!confirm('Log out? Maps saved in your account are removed from this computer (log in again to get them back). Maps you never saved to the account stay here.')) return;
    cloudQueue.then(function() { return cloudFetch('/logout', { method: 'POST', body: {} }); }).catch(function() {}).then(function() {
      cloudUser = null;
      dropSyncedMaps();
      renderAccountBar();
    });
  }

  accountForm.addEventListener('submit', function(e) {
    e.preventDefault();
    var email = accountEmail.value.trim();
    var password = accountPassword.value;
    var needsEmail = accountMode === 'login' || accountMode === 'register' || accountMode === 'forgot';
    if (needsEmail && !email) { setAccountMsg('Enter your e-mail address.', true); return; }
    if (accountMode !== 'forgot' && !password) { setAccountMsg('Enter your password.', true); return; }
    accountSubmit.disabled = true;
    setAccountMsg('Working…', false);
    var req;
    if (accountMode === 'register') {
      req = cloudFetch('/register', { method: 'POST', body: { email: email, password: password } }).then(function() {
        openAccountModal('login', 'Almost done! If ' + email + ' can receive mail, a confirmation link is on its way. Open it, then log in here.');
      });
    } else if (accountMode === 'forgot') {
      req = cloudFetch('/forgot', { method: 'POST', body: { email: email } }).then(function() {
        setAccountMsg('If that address has an account, a link to choose a new password is on its way. It works for one hour.', false);
      });
    } else if (accountMode === 'reset') {
      req = cloudFetch('/reset', { method: 'POST', body: { token: accountResetToken, password: password } }).then(function() {
        accountResetToken = null;
        openAccountModal('login', 'Password changed. You can log in now.');
      });
    } else if (accountMode === 'delete') {
      req = cloudFetch('/account/delete', { method: 'POST', body: { password: password } }).then(function() {
        cloudUser = null;
        dropSyncedMaps();
        renderAccountBar();
        closeAccountModal();
      });
    } else {
      req = cloudFetch('/login', { method: 'POST', body: { email: email, password: password } }).then(function(res) {
        closeAccountModal();
        return acctStartSession(res, true);
      });
    }
    req.catch(function(err) {
      setAccountMsg(err.message, true);
      if (err.code === 'unverified') accountResend.hidden = false;
    }).then(function() { accountSubmit.disabled = false; });
  });

  accountSwitch.addEventListener('click', function() { openAccountModal(accountMode === 'login' ? 'register' : 'login'); });
  accountForgot.addEventListener('click', function() { openAccountModal('forgot'); });
  accountResend.addEventListener('click', function() {
    var email = accountEmail.value.trim();
    if (!email) { setAccountMsg('Enter your e-mail address above first.', true); return; }
    cloudFetch('/resend', { method: 'POST', body: { email: email } })
      .then(function() { setAccountMsg('If that account is waiting for confirmation, a new link is on its way.', false); })
      .catch(function(err) { setAccountMsg(err.message, true); });
  });
  document.getElementById('account-close').addEventListener('click', closeAccountModal);
  accountModal.addEventListener('mousedown', function(e) { if (e.target === accountModal) closeAccountModal(); });
  document.addEventListener('keydown', function(e) { if (e.key === 'Escape' && !accountModal.hidden) closeAccountModal(); });

  function shareMap(sid, btn) {
    function say(text) {
      var original = btn.textContent;
      btn.textContent = text;
      setTimeout(function() { btn.textContent = original; }, 1800);
    }
    var link = location.origin + location.pathname + '#map=' + sid;
    function fallback() { window.prompt('Copy this link to share your map:', link); }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(link).then(function() { say('Link copied'); }, fallback);
    } else {
      fallback();
    }
  }

  renderAccountBar();
  (function() {
    var h = location.hash;
    var resetMatch = /^#reset=([A-Za-z0-9_-]{20,100})$/.exec(h);
    if (resetMatch) {
      accountResetToken = resetMatch[1];
      location.hash = '';
      openAccountModal('reset');
    } else if (h === '#verified') {
      location.hash = '';
      openAccountModal('login', 'E-mail confirmed. You can log in now.');
    } else if (h === '#verify-failed') {
      location.hash = '';
      openAccountModal('login', 'That confirmation link is invalid or has expired. Log in and we can send you a new one.');
    }
  })();
  cloudFetch('/me').then(function(me) {
    if (me.loggedIn) acctStartSession(me, false);
  }).catch(function() {});

'''

WORKER_JS = r'''
// Civitas accounts and map sharing. Runs as a Cloudflare Worker.
// Bindings (Worker -> Settings -> Bindings):
//   DB     the D1 database (run schema.sql in it)
//   MAPS   a private R2 bucket
//   EMAIL  the Email Service sending binding (type "send_email")
// Every saved map gets a number (1, 2, 3, ...). A map is PRIVATE until its owner makes it public. Anyone with the number can view a
// public map; only the owner can change or delete it.

const ALLOWED_ORIGINS = __ALLOWED_ORIGINS__;
const SITE_ORIGIN = ALLOWED_ORIGINS[0];
const FROM_EMAIL = __FROM_EMAIL__;
const PBKDF2_ITERATIONS = 100000;            // the most Workers allow
const SESSION_DAYS = 30;
const VERIFY_HOURS = 24;
const RESET_HOURS = 1;
const MAX_MAPS_PER_USER = 60;
const MAX_MAP_BYTES = 8 * 1024 * 1024;       // one saved map, compressed
const MAX_TOTAL_BYTES = 150 * 1024 * 1024;   // all of one account's maps, compressed
const COOKIE = 'civ_session';

class HttpError extends Error {
  constructor(status, code, message) { super(message); this.status = status; this.code = code; }
}

export default {
  async fetch(request, env) {
    const origin = request.headers.get('Origin');
    const cors = corsHeaders(origin);
    if (request.method === 'OPTIONS') return new Response(null, { status: 204, headers: cors });
    try {
      const res = await route(request, env);
      const headers = new Headers(res.headers);
      cors.forEach((value, name) => headers.set(name, value));
      return new Response(res.body, { status: res.status, headers });
    } catch (err) {
      if (err instanceof HttpError) return json({ message: err.message, code: err.code }, err.status, {}, cors);
      console.error(err);
      return json({ message: 'Server error. Please try again.' }, 500, {}, cors);
    }
  }
};

function corsHeaders(origin) {
  const h = new Headers();
  h.set('Vary', 'Origin');
  if (origin && ALLOWED_ORIGINS.includes(origin)) {
    h.set('Access-Control-Allow-Origin', origin);
    h.set('Access-Control-Allow-Credentials', 'true');
    h.set('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
    h.set('Access-Control-Allow-Headers', 'Content-Type, X-Civitas, X-Map-Name, X-Map-State, X-Map-Id');
    h.set('Access-Control-Expose-Headers', 'X-Map-Name, X-Map-State, X-Map-Mine, X-Map-Updated');
    h.set('Access-Control-Max-Age', '86400');
  }
  return h;
}

function json(obj, status, extra, cors) {
  const h = new Headers({ 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff' });
  for (const k of Object.keys(extra || {})) h.append(k, extra[k]);
  if (cors) cors.forEach((value, name) => h.set(name, value));
  return new Response(JSON.stringify(obj), { status: status || 200, headers: h });
}

const now = () => Math.floor(Date.now() / 1000);

async function route(request, env) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, '') || '/';
  const method = request.method;
  if (method !== 'GET' && method !== 'HEAD') {
    // Only the site's own pages may change anything (blocks other websites from acting for a logged-in visitor).
    if (request.headers.get('X-Civitas') !== '1') throw new HttpError(403, 'forbidden', 'Request not allowed.');
    if (!ALLOWED_ORIGINS.includes(request.headers.get('Origin') || '')) throw new HttpError(403, 'forbidden', 'Request not allowed.');
  }
  if (path === '/') return json({ ok: true });
  if (method === 'GET' && path === '/me') return me(request, env);
  if (method === 'GET' && path === '/verify') return verifyEmail(request, env);
  if (method === 'POST' && path === '/register') return register(request, env);
  if (method === 'POST' && path === '/resend') return resend(request, env);
  if (method === 'POST' && path === '/login') return login(request, env);
  if (method === 'POST' && path === '/logout') return logout(request, env);
  if (method === 'POST' && path === '/forgot') return forgot(request, env);
  if (method === 'POST' && path === '/reset') return resetPassword(request, env);
  if (method === 'POST' && path === '/account/delete') return deleteAccount(request, env);
  if (method === 'GET' && path === '/maps') return listMaps(request, env);
  if (method === 'POST' && path === '/maps/save') return saveMap(request, env);
  if (method === 'POST' && path === '/maps/delete') return deleteMap(request, env);
  if (method === 'POST' && path === '/maps/visibility') return setVisibility(request, env);
  const m = /^\/maps\/(\d{1,12})$/.exec(path);
  if (method === 'GET' && m) return getMap(request, env, parseInt(m[1], 10));
  throw new HttpError(404, 'not_found', 'Not found.');
}

// ---------- helpers ----------
function bytesToB64(bytes) { let s = ''; for (const b of bytes) s += String.fromCharCode(b); return btoa(s); }
function b64ToBytes(b64) { const s = atob(b64); const out = new Uint8Array(s.length); for (let i = 0; i < s.length; i++) out[i] = s.charCodeAt(i); return out; }
function bytesToB64Url(bytes) { return bytesToB64(bytes).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, ''); }
function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a[i] ^ b[i];
  return d === 0;
}
async function sha256hex(text) {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('');
}
async function pbkdf2(password, salt, iterations) {
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(password), 'PBKDF2', false, ['deriveBits']);
  return new Uint8Array(await crypto.subtle.deriveBits({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations }, key, 256));
}
async function hashPassword(password) {
  const salt = crypto.getRandomValues(new Uint8Array(16));
  const hash = await pbkdf2(password, salt, PBKDF2_ITERATIONS);
  return 'pbkdf2$' + PBKDF2_ITERATIONS + '$' + bytesToB64(salt) + '$' + bytesToB64(hash);
}
async function checkPassword(password, stored) {
  const parts = String(stored).split('$');
  if (parts.length !== 4 || parts[0] !== 'pbkdf2') return false;
  const hash = await pbkdf2(password, b64ToBytes(parts[2]), parseInt(parts[1], 10));
  return safeEqual(hash, b64ToBytes(parts[3]));
}
function getCookie(request, name) {
  const header = request.headers.get('Cookie') || '';
  for (const part of header.split(';')) {
    const i = part.indexOf('=');
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim();
  }
  return null;
}
function sessionCookie(token, maxAge) {
  return COOKIE + '=' + token + '; HttpOnly; Secure; SameSite=Lax; Path=/; Max-Age=' + maxAge;
}
async function readJson(request) {
  try { return await request.json(); } catch (e) { throw new HttpError(400, 'bad_request', 'The request was not valid.'); }
}
function normEmail(v) {
  if (typeof v !== 'string') return '';
  const e = v.trim();
  return e.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(e) ? e : '';
}
function clientIp(request) { return request.headers.get('CF-Connecting-IP') || 'unknown'; }

// Counts recent tries by a key (an IP address, or an e-mail address) and refuses once there are too many.
async function rateLimit(env, key, kind, max, windowSeconds) {
  const row = await env.DB.prepare('SELECT COUNT(*) AS n FROM attempts WHERE ip = ? AND kind = ? AND at > ?').bind(key, kind, now() - windowSeconds).first();
  if (row && row.n >= max) throw new HttpError(429, 'rate_limited', 'Too many attempts. Please wait a while and try again.');
  await env.DB.prepare('INSERT INTO attempts (ip, kind, at) VALUES (?, ?, ?)').bind(key, kind, now()).run();
  if (Math.random() < 0.02) {
    await env.DB.prepare('DELETE FROM attempts WHERE at < ?').bind(now() - 86400).run();
    await env.DB.prepare('DELETE FROM sessions WHERE expires < ?').bind(now()).run();
    await env.DB.prepare('DELETE FROM tokens WHERE expires < ?').bind(now()).run();
  }
}
async function currentUser(request, env) {
  const token = getCookie(request, COOKIE);
  if (!token || token.length < 20 || token.length > 100) return null;
  const hash = await sha256hex(token);
  return await env.DB.prepare('SELECT u.id AS id, u.email AS email FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires > ?').bind(hash, now()).first();
}
async function requireUser(request, env) {
  const user = await currentUser(request, env);
  if (!user) throw new HttpError(401, 'not_logged_in', 'Please log in first.');
  return user;
}
async function startSession(env, userId, email) {
  const token = bytesToB64Url(crypto.getRandomValues(new Uint8Array(32)));
  const maxAge = SESSION_DAYS * 86400;
  await env.DB.prepare('INSERT INTO sessions (token_hash, user_id, expires) VALUES (?, ?, ?)').bind(await sha256hex(token), userId, now() + maxAge).run();
  return json({ email }, 200, { 'Set-Cookie': sessionCookie(token, maxAge) });
}

// One-time links sent by e-mail (confirm address, reset password). Only a hash of the token is stored.
async function issueToken(env, userId, kind, ttlSeconds) {
  const token = bytesToB64Url(crypto.getRandomValues(new Uint8Array(32)));
  await env.DB.prepare('DELETE FROM tokens WHERE user_id = ? AND kind = ?').bind(userId, kind).run();
  await env.DB.prepare('INSERT INTO tokens (token_hash, user_id, kind, expires) VALUES (?, ?, ?, ?)').bind(await sha256hex(token), userId, kind, now() + ttlSeconds).run();
  return token;
}
async function takeToken(env, token, kind) {
  if (typeof token !== 'string' || token.length < 20 || token.length > 100) return null;
  const hash = await sha256hex(token);
  const row = await env.DB.prepare('SELECT user_id, expires FROM tokens WHERE token_hash = ? AND kind = ?').bind(hash, kind).first();
  if (!row) return null;
  await env.DB.prepare('DELETE FROM tokens WHERE token_hash = ?').bind(hash).run();
  return row.expires > now() ? row.user_id : null;
}

async function sendMail(env, to, subject, text) {
  if (!env.EMAIL) {
    console.error('The EMAIL binding is missing: add it under Settings -> Bindings.');
    throw new HttpError(500, 'mail_not_set_up', 'E-mail sending is not set up on the server yet.');
  }
  try {
    await env.EMAIL.send({ from: { email: FROM_EMAIL, name: 'Civitas' }, to, subject, text });
  } catch (e) {
    console.error('Sending e-mail failed:', e && e.code, e && e.message);
    throw new HttpError(502, 'mail_failed', 'We could not send the e-mail right now. Please try again in a few minutes.');
  }
}
async function sendVerification(env, request, user) {
  const token = await issueToken(env, user.id, 'verify', VERIFY_HOURS * 3600);
  const link = new URL(request.url).origin + '/verify?token=' + token;
  await sendMail(env, user.email, 'Confirm your Civitas account',
    'Welcome to Civitas!\n\nConfirm your e-mail address by opening this link (it works for ' + VERIFY_HOURS + ' hours):\n\n' + link +
    '\n\nIf you did not create an account, you can ignore this e-mail.\n');
}
async function sendReset(env, user) {
  const token = await issueToken(env, user.id, 'reset', RESET_HOURS * 3600);
  const link = SITE_ORIGIN + '/#reset=' + token;
  await sendMail(env, user.email, 'Reset your Civitas password',
    'Someone asked to reset the password of this Civitas account.\n\nTo choose a new password, open this link (it works for ' + RESET_HOURS + ' hour and only once):\n\n' + link +
    '\n\nIf you did not ask for this, you can ignore this e-mail: your password has not changed.\n');
}

// ---------- accounts ----------
async function me(request, env) {
  const user = await currentUser(request, env);
  return json(user ? { loggedIn: true, email: user.email } : { loggedIn: false });
}

async function register(request, env) {
  await rateLimit(env, clientIp(request), 'register', 5, 3600);
  const body = await readJson(request);
  const email = normEmail(body.email);
  const password = typeof body.password === 'string' ? body.password : '';
  if (!email) throw new HttpError(400, 'bad_email', 'Enter a valid e-mail address.');
  if (password.length < 10 || password.length > 200) throw new HttpError(400, 'bad_password', 'Passwords must be 10-200 characters.');
  const lc = email.toLowerCase();
  await rateLimit(env, lc, 'mail', 4, 3600);
  const same = { ok: true };   // the answer never says whether the address already had an account
  const existing = await env.DB.prepare('SELECT id, email, verified FROM users WHERE email_lc = ?').bind(lc).first();
  if (existing) {
    if (existing.verified) {
      await sendMail(env, existing.email, 'You already have a Civitas account',
        'Someone (hopefully you) tried to create a Civitas account with this e-mail address, but it already has one.\n\nLog in at ' + SITE_ORIGIN +
        ', or use "Forgot password?" there if you cannot remember your password.\n\nIf this was not you, you can ignore this e-mail.\n');
    } else {
      await sendVerification(env, request, existing);
    }
    return json(same);
  }
  const hash = await hashPassword(password);
  let result;
  try {
    result = await env.DB.prepare('INSERT INTO users (email, email_lc, pass, verified, created) VALUES (?, ?, ?, 0, ?)').bind(email, lc, hash, now()).run();
  } catch (e) {
    return json(same);   // someone registered the same address a moment ago
  }
  await sendVerification(env, request, { id: result.meta.last_row_id, email });
  return json(same);
}

async function verifyEmail(request, env) {
  await rateLimit(env, clientIp(request), 'verify', 30, 3600);
  const uid = await takeToken(env, new URL(request.url).searchParams.get('token'), 'verify');
  if (uid) await env.DB.prepare('UPDATE users SET verified = 1 WHERE id = ?').bind(uid).run();
  return new Response(null, { status: 302, headers: { Location: SITE_ORIGIN + (uid ? '/#verified' : '/#verify-failed'), 'Cache-Control': 'no-store' } });
}

async function resend(request, env) {
  await rateLimit(env, clientIp(request), 'mail', 8, 3600);
  const email = normEmail((await readJson(request)).email);
  if (email) {
    await rateLimit(env, email.toLowerCase(), 'mail', 4, 3600);
    const user = await env.DB.prepare('SELECT id, email, verified FROM users WHERE email_lc = ?').bind(email.toLowerCase()).first();
    if (user && !user.verified) {
      try { await sendVerification(env, request, user); } catch (e) { console.error('resend failed', e && e.message); }
    }
  }
  return json({ ok: true });
}

async function login(request, env) {
  await rateLimit(env, clientIp(request), 'login', 10, 900);
  const body = await readJson(request);
  const email = normEmail(body.email);
  const password = typeof body.password === 'string' ? body.password.slice(0, 200) : '';
  const row = email ? await env.DB.prepare('SELECT id, email, pass, verified FROM users WHERE email_lc = ?').bind(email.toLowerCase()).first() : null;
  if (!row) {
    await pbkdf2(password, new Uint8Array(16), PBKDF2_ITERATIONS);   // same work either way, so timing does not reveal who exists
    throw new HttpError(401, 'bad_login', 'Wrong e-mail or password.');
  }
  if (!(await checkPassword(password, row.pass))) throw new HttpError(401, 'bad_login', 'Wrong e-mail or password.');
  if (!row.verified) throw new HttpError(403, 'unverified', 'Please confirm your e-mail address first: open the link we sent you.');
  return startSession(env, row.id, row.email);
}

async function logout(request, env) {
  const token = getCookie(request, COOKIE);
  if (token) await env.DB.prepare('DELETE FROM sessions WHERE token_hash = ?').bind(await sha256hex(token)).run();
  return json({ ok: true }, 200, { 'Set-Cookie': sessionCookie('', 0) });
}

async function forgot(request, env) {
  await rateLimit(env, clientIp(request), 'mail', 8, 3600);
  const email = normEmail((await readJson(request)).email);
  if (email) {
    await rateLimit(env, email.toLowerCase(), 'mail', 4, 3600);
    const user = await env.DB.prepare('SELECT id, email FROM users WHERE email_lc = ?').bind(email.toLowerCase()).first();
    if (user) {
      try { await sendReset(env, user); } catch (e) { console.error('reset mail failed', e && e.message); }
    }
  }
  return json({ ok: true });   // the same answer whether or not the address has an account
}

async function resetPassword(request, env) {
  await rateLimit(env, clientIp(request), 'login', 10, 900);
  const body = await readJson(request);
  const password = typeof body.password === 'string' ? body.password : '';
  if (password.length < 10 || password.length > 200) throw new HttpError(400, 'bad_password', 'Passwords must be 10-200 characters.');
  const uid = await takeToken(env, body.token, 'reset');
  if (!uid) throw new HttpError(400, 'bad_token', 'That reset link is invalid or has expired. Ask for a new one.');
  const hash = await hashPassword(password);
  await env.DB.batch([
    env.DB.prepare('UPDATE users SET pass = ?, verified = 1 WHERE id = ?').bind(hash, uid),   // opening the link proves the address is theirs
    env.DB.prepare('DELETE FROM sessions WHERE user_id = ?').bind(uid),                       // everyone is logged out
    env.DB.prepare('DELETE FROM tokens WHERE user_id = ?').bind(uid)
  ]);
  return json({ ok: true });
}

async function deleteAccount(request, env) {
  const user = await requireUser(request, env);
  await rateLimit(env, clientIp(request), 'login', 10, 900);
  const body = await readJson(request);
  const password = typeof body.password === 'string' ? body.password : '';
  const row = await env.DB.prepare('SELECT pass FROM users WHERE id = ?').bind(user.id).first();
  if (!row || !(await checkPassword(password.slice(0, 200), row.pass))) throw new HttpError(401, 'bad_login', 'Wrong password.');
  const maps = await env.DB.prepare('SELECT id FROM maps WHERE user_id = ?').bind(user.id).all();
  const keys = (maps.results || []).map(r => 'maps/' + r.id);
  for (let i = 0; i < keys.length; i += 500) await env.MAPS.delete(keys.slice(i, i + 500));
  await env.DB.batch([
    env.DB.prepare('DELETE FROM maps WHERE user_id = ?').bind(user.id),
    env.DB.prepare('DELETE FROM sessions WHERE user_id = ?').bind(user.id),
    env.DB.prepare('DELETE FROM tokens WHERE user_id = ?').bind(user.id),
    env.DB.prepare('DELETE FROM users WHERE id = ?').bind(user.id)
  ]);
  return json({ ok: true }, 200, { 'Set-Cookie': sessionCookie('', 0) });
}

// ---------- maps ----------
async function listMaps(request, env) {
  const user = await requireUser(request, env);
  const rows = await env.DB.prepare('SELECT id, name, state, size, updated, is_public AS public FROM maps WHERE user_id = ? ORDER BY updated DESC').bind(user.id).all();
  return json({ maps: rows.results || [] });
}

async function getMap(request, env, id) {
  const row = await env.DB.prepare('SELECT id, user_id, name, state, updated, is_public FROM maps WHERE id = ?').bind(id).first();
  const user = await currentUser(request, env);
  const mine = !!row && !!user && user.id === row.user_id;
  // A private map looks exactly like a map that does not exist.
  if (!row || (!row.is_public && !mine)) throw new HttpError(404, 'not_found', 'That map could not be found.');
  const object = await env.MAPS.get('maps/' + id);
  if (!object) throw new HttpError(404, 'not_found', 'That map could not be found.');
  return new Response(object.body, {
    status: 200,
    headers: {
      'Content-Type': 'application/gzip',
      'Cache-Control': 'private, no-cache',
      'X-Content-Type-Options': 'nosniff',
      'X-Map-Name': encodeURIComponent(row.name),
      'X-Map-State': row.state,
      'X-Map-Mine': mine ? '1' : '0',
      'X-Map-Updated': String(row.updated)
    }
  });
}

async function saveMap(request, env) {
  const user = await requireUser(request, env);
  let name = '';
  try { name = decodeURIComponent(request.headers.get('X-Map-Name') || ''); } catch (e) { name = ''; }
  name = name.trim();
  if (!name || name.length > 80 || /[\u0000-\u001f]/.test(name)) throw new HttpError(400, 'bad_name', 'Map names are 1-80 characters.');
  const state = (request.headers.get('X-Map-State') || '').trim();
  if (!/^[A-Za-z0-9-]{1,16}$/.test(state)) throw new HttpError(400, 'bad_state', 'This map has no valid state.');
  const idHeader = (request.headers.get('X-Map-Id') || '').trim();
  const id = /^\d{1,12}$/.test(idHeader) ? parseInt(idHeader, 10) : null;
  const declared = parseInt(request.headers.get('Content-Length') || '0', 10);
  if (declared > MAX_MAP_BYTES) throw new HttpError(413, 'too_big', 'That map is too large to save to an account.');
  const buf = await request.arrayBuffer();
  const u = new Uint8Array(buf);
  if (u.length < 20 || u.length > MAX_MAP_BYTES) throw new HttpError(413, 'too_big', 'That map is too large to save to an account.');
  if (u[0] !== 0x1f || u[1] !== 0x8b) throw new HttpError(400, 'bad_request', 'The map was not sent in the right format.');
  const usage = await env.DB.prepare('SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS total FROM maps WHERE user_id = ?').bind(user.id).first();
  const updated = Date.now();
  if (id !== null) {
    const row = await env.DB.prepare('SELECT size FROM maps WHERE id = ? AND user_id = ?').bind(id, user.id).first();
    if (!row) throw new HttpError(404, 'not_found', 'That map is not in your account.');
    if (usage.total - row.size + u.length > MAX_TOTAL_BYTES) throw new HttpError(413, 'quota', 'Your account is full. Delete some saved maps first.');
    await env.MAPS.put('maps/' + id, buf, { httpMetadata: { contentType: 'application/gzip' } });
    await env.DB.prepare('UPDATE maps SET name = ?, state = ?, size = ?, updated = ? WHERE id = ? AND user_id = ?').bind(name, state, u.length, updated, id, user.id).run();
    return json({ id, updated });
  }
  if (usage.n >= MAX_MAPS_PER_USER) throw new HttpError(413, 'quota', 'Your account is full (' + MAX_MAPS_PER_USER + ' maps). Delete some saved maps first.');
  if (usage.total + u.length > MAX_TOTAL_BYTES) throw new HttpError(413, 'quota', 'Your account is full. Delete some saved maps first.');
  const inserted = await env.DB.prepare('INSERT INTO maps (user_id, name, state, size, is_public, created, updated) VALUES (?, ?, ?, ?, 0, ?, ?)').bind(user.id, name, state, u.length, updated, updated).run();
  const newId = inserted.meta.last_row_id;
  try {
    await env.MAPS.put('maps/' + newId, buf, { httpMetadata: { contentType: 'application/gzip' } });
  } catch (e) {
    await env.DB.prepare('DELETE FROM maps WHERE id = ?').bind(newId).run();
    throw e;
  }
  return json({ id: newId, updated });
}

async function setVisibility(request, env) {
  const user = await requireUser(request, env);
  const body = await readJson(request);
  const id = Number.isInteger(body.id) ? body.id : NaN;
  if (!(id > 0) || typeof body.public !== 'boolean') throw new HttpError(400, 'bad_request', 'The request was not valid.');
  const res = await env.DB.prepare('UPDATE maps SET is_public = ? WHERE id = ? AND user_id = ?').bind(body.public ? 1 : 0, id, user.id).run();
  if (!res.meta || !res.meta.changes) throw new HttpError(404, 'not_found', 'That map is not in your account.');
  return json({ ok: true, public: body.public });
}

async function deleteMap(request, env) {
  const user = await requireUser(request, env);
  const body = await readJson(request);
  const id = Number.isInteger(body.id) ? body.id : NaN;
  if (!(id > 0)) throw new HttpError(400, 'bad_request', 'The request was not valid.');
  const row = await env.DB.prepare('SELECT id FROM maps WHERE id = ? AND user_id = ?').bind(id, user.id).first();
  if (!row) return json({ ok: true });
  await env.MAPS.delete('maps/' + id);
  await env.DB.prepare('DELETE FROM maps WHERE id = ? AND user_id = ?').bind(id, user.id).run();
  return json({ ok: true });
}
'''

SCHEMA_SQL = '''-- Civitas accounts database. Run this once in the D1 database's Console tab.
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL,
  email_lc TEXT NOT NULL UNIQUE,
  pass TEXT NOT NULL,
  verified INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
-- One-time links sent by e-mail (confirm address, reset password); only a hash of each link's secret is kept.
CREATE TABLE IF NOT EXISTS tokens (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tokens_user ON tokens(user_id, kind);
-- AUTOINCREMENT: the first map ever saved is number 1, the next is 2, and a number is never used twice (even after a delete).
-- is_public: 0 = only the owner can open it (the default), 1 = anyone with the number can view it.
CREATE TABLE IF NOT EXISTS maps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL,
  name TEXT NOT NULL,
  state TEXT NOT NULL,
  size INTEGER NOT NULL,
  is_public INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS maps_user ON maps(user_id);
-- Recent tries by IP address or e-mail address, for rate limiting (the column is called ip but also holds e-mail addresses).
CREATE TABLE IF NOT EXISTS attempts (
  ip TEXT NOT NULL,
  kind TEXT NOT NULL,
  at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS attempts_ip ON attempts(ip, kind, at);
'''


# ============================================================================
# The page
# Patches the finished page: favicon inline, data shim, login window and bar, save/delete/share hooks.
# ============================================================================
NEW_NAMES = ["CLOUD_API", "cloudUser", "cloudQueue", "cloudRequest", "cloudFetch", "cloudLostSession", "cloudPush", "cloudDelete",
             "cloudLoad", "cloudPull", "loadSharedMap", "dropSyncedMaps", "renderAccountBar", "setAccountMsg", "openAccountModal",
             "closeAccountModal", "acctStartSession", "accountLogout", "shareMap", "gzipText", "gunzipToText", "accountMode",
             "accountBar", "accountModal", "accountForm", "accountTitle", "accountEmail", "accountPassword", "accountMsg",
             "accountSubmit", "accountSwitch", "accountForgot", "accountResend", "accountResetToken", "cloudSetPublic", "cloudSid", "linkBtn", "pubBtn"]


def replace_once(text, old, new, what):
    n = text.count(old)
    if n != 1:
        raise SystemExit(
            "\nCould not patch the page: expected to find the %s exactly once but found it %d times.\n"
            "The page (ElectionCordCivitas.html) is probably out of date or was changed. Run build_all.py again so the page is "
            "rewritten, then run this script again.\n" % (what, n))
    return text.replace(old, new)


def patch_page(html, cfg, keys):
    html = html.replace("\r\n", "\n")
    if "wp-json/civitas" in html or "CLOUD_API" in html:
        raise SystemExit(
            "\nThe page still has the old accounts code in it. Run build_all.py once (any state; it only rewrites the page when the\n"
            "data has not changed) so the page is current, then run this script again.\n")
    for name in NEW_NAMES:
        if re.search(r"(?:function|var|let|const)\s+" + re.escape(name) + r"\b", html):
            raise SystemExit("\nThe page already defines '%s', which the accounts code needs. Nothing was written.\n" % name)

    # favicon: inline, so the page really is one file
    if os.path.exists(FAVICON_PATH):
        with open(FAVICON_PATH, "rb") as f:
            uri = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode("ascii")
        html = replace_once(html, '<link rel="icon" type="image/jpeg" href="favicon.jpg">', '<link rel="icon" type="image/jpeg" href="%s">' % uri, "favicon link")
        html = replace_once(html, '<link rel="apple-touch-icon" href="favicon.jpg">', '<link rel="apple-touch-icon" href="%s">' % uri, "apple-touch-icon link")

    # the data shim, in the page and in the block workers
    shim = SHIM_JS.replace("__DATA_BASE__", json.dumps(cfg["data_base"])).replace("__KEYS__", json.dumps({k: 1 for k in keys}))
    if "</script" in shim.lower():
        raise SystemExit("internal error: the shim contains a script end tag")
    poly = '<script src="https://cdn.jsdelivr.net/npm/polygon-clipping@0.15.7/dist/polygon-clipping.umd.js"></script>'
    html = replace_once(html, poly, "<script>" + shim + "</script>\n" + poly, "polygon-clipping script tag")
    worker_tag = '<script type="text/plain" id="civitas-worker-src">'
    html = replace_once(html, worker_tag, worker_tag + "\n" + shim, "block worker source tag")

    # login window, bar and style
    html = replace_once(html, '<div id="home-screen">', "<style>" + ACCOUNT_CSS + "</style>\n" + ACCOUNT_HTML + '<div id="home-screen">', "home screen")
    html = replace_once(html, '<div class="home-hero">', '<div class="home-hero">\n    <div id="account-bar"></div>', "home hero")

    # the account code itself goes inside the app, next to the map export code
    account_js = ACCOUNT_JS.replace("__API_BASE__", json.dumps(cfg["api_base"]))
    html = replace_once(html, "  function exportMapFile(name, payload, liveShapes) {", account_js + "  function exportMapFile(name, payload, liveShapes) {", "exportMapFile function")

    # saving a map also saves it to the account
    html = replace_once(
        html,
        "      renderHomeSavedList();\n      hasUnsavedChanges = false;\n      saveDraft();\n      flashSaveButton();",
        "      cloudPush(name);\n      renderHomeSavedList();\n      hasUnsavedChanges = false;\n      saveDraft();\n      flashSaveButton();",
        "save-map code")
    # deleting a map also deletes it from the account
    html = replace_once(
        html,
        "        delete all2[name];\n        writeSavedMaps(all2);",
        "        var cloudSid = all2[name] && all2[name].sid;\n        delete all2[name];\n        writeSavedMaps(all2);\n        cloudDelete(cloudSid);",
        "delete-map code")
    # a Copy link button on saved maps that live in an account
    html = replace_once(
        html,
        "      actionTd.appendChild(shareBtn);\n",
        "      actionTd.appendChild(shareBtn);\n"
        "      if (payload.sid) {\n"
        "        var pubBtn = document.createElement('button');\n"
        "        pubBtn.className = 'home-map-share';\n"
        "        pubBtn.type = 'button';\n"
        "        pubBtn.textContent = payload.pub ? 'Make private' : 'Make public';\n"
        "        pubBtn.title = payload.pub ? 'Only you will be able to open this map' : 'Let anyone with the link view this map';\n"
        "        pubBtn.addEventListener('click', function(e) { e.stopPropagation(); cloudSetPublic(payload.sid, !payload.pub); });\n"
        "        actionTd.appendChild(pubBtn);\n"
        "        if (payload.pub) {\n"
        "          var linkBtn = document.createElement('button');\n"
        "          linkBtn.className = 'home-map-share';\n"
        "          linkBtn.type = 'button';\n"
        "          linkBtn.textContent = 'Copy link';\n"
        "          linkBtn.title = 'Copy a link anyone can open to view this map (map number ' + payload.sid + ')';\n"
        "          linkBtn.addEventListener('click', function(e) { e.stopPropagation(); shareMap(payload.sid, linkBtn); });\n"
        "          actionTd.appendChild(linkBtn);\n"
        "        }\n"
        "      }\n",
        "saved map action buttons")
    # opening a link to a shared map
    html = replace_once(
        html,
        "    var shared = /map=(\\d+)/.exec(location.hash);\n    var m = /draft=(\\d+)/.exec(location.hash) || shared;",
        "    var shared = /map=(\\d+)/.exec(location.hash);\n"
        "    if (shared && !/draft=(\\d+)/.test(location.hash)) { loadSharedMap(parseInt(shared[1], 10)); return; }\n"
        "    var m = /draft=(\\d+)/.exec(location.hash);",
        "restoreFromHash code")
    return html


def find_state_keys(html):
    keys = []
    for k in re.findall(r"dataDir:\s*'data/([A-Za-z0-9_-]+)/'", html):
        if k not in keys:
            keys.append(k)
    if not keys:
        raise SystemExit("\nNo states found in the page. Run build_all.py first.\n")
    return keys


# ============================================================================
# State packs
# One file per state: every file in data/<STATE>/ laid end to end, plus a small index of where each one sits.
# ============================================================================
def scan_state_files(key):
    root = os.path.join(DATA_DIR, key)
    if not os.path.isdir(root):
        raise SystemExit("\nThe page lists the state %s but %s does not exist. Run build_all.py for that state.\n" % (key, root))
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fn in sorted(filenames):
            if fn.startswith(".") or fn in SKIP_FILES:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            files.append((rel, full))
    files.sort()
    return files


def state_signature(files):
    h = hashlib.sha256()
    h.update(("civitas-pack-%d\n" % PACK_FORMAT).encode())
    for rel, full in files:
        st = os.stat(full)
        h.update(("%s|%d|%d\n" % (rel, st.st_size, st.st_mtime_ns)).encode("utf-8"))
    return h.hexdigest()


def write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def build_pack(key, files, sig):
    """Writes data/<KEY>.<id>.pack and data/<KEY>.index.json. Files that are already .gz go in as they are; plain files are
    gzipped (the page unzips them again), so the pack is much smaller than the folder."""
    pack_name = "%s.%s.pack" % (key, sig[:12])
    pack_path = os.path.join(DATA_OUT, pack_name)
    tmp = pack_path + ".tmp"
    index = {}
    offset = 0
    t0 = time.time()
    with open(tmp, "wb") as out:
        for i, (rel, full) in enumerate(files):
            with open(full, "rb") as f:
                data = f.read()
            if rel.endswith(".gz"):
                enc = 0
            else:
                data = gzip.compress(data, 6, mtime=0)
                enc = 1
            out.write(data)
            index[rel] = [offset, len(data), enc]
            offset += len(data)
            if (i + 1) % 2000 == 0:
                print("    %s: %d of %d files" % (key, i + 1, len(files)), flush=True)
    os.replace(tmp, pack_path)
    doc = {"v": PACK_FORMAT, "pack": pack_name, "size": offset, "built": int(time.time()), "files": index}
    write_atomic(os.path.join(DATA_OUT, key + ".index.json"), json.dumps(doc, separators=(",", ":")).encode("utf-8"))
    # older versions of this state's pack are no longer needed
    for fn in os.listdir(DATA_OUT):
        if fn.startswith(key + ".") and fn.endswith(".pack") and fn != pack_name and re.fullmatch(re.escape(key) + r"\.[0-9a-f]{12}\.pack", fn):
            os.remove(os.path.join(DATA_OUT, fn))
    print("  %s: %d files -> %s (%.1f MB) in %.0fs" % (key, len(files), pack_name, offset / 1048576.0, time.time() - t0), flush=True)
    return pack_name


def build_packs(keys, only):
    os.makedirs(DATA_OUT, exist_ok=True)
    try:
        with open(BUILD_INFO, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        info = {}
    info.setdefault("packs", {})
    built = skipped = 0
    for key in keys:
        if only and key not in only:
            continue
        files = scan_state_files(key)
        sig = state_signature(files)
        prev = info["packs"].get(key)
        if (prev and prev.get("sig") == sig and os.path.exists(os.path.join(DATA_OUT, prev.get("pack", "")))
                and os.path.exists(os.path.join(DATA_OUT, key + ".index.json"))):
            print("  %s: unchanged, keeping %s" % (key, prev["pack"]))
            skipped += 1
            continue
        pack = build_pack(key, files, sig)
        info["packs"][key] = {"sig": sig, "pack": pack}
        with open(BUILD_INFO, "w", encoding="utf-8") as f:
            json.dump(info, f, indent=1)
        built += 1
    return built, skipped


# ============================================================================
# Setup files and instructions
# ============================================================================
INSTRUCTIONS = r'''CIVITAS WEBSITE: UPLOAD INSTRUCTIONS
Domain: __DOMAIN__     (made __WHEN__)

What you have (all in __OUT__):
  site\index.html          the whole app as one file                     -> Cloudflare Pages      (https://__DOMAIN__)
  data\*.pack, *.index.json  one pack + one index per state              -> R2 bucket __DATA_BUCKET__   (https://__DATA_HOST__)
  setup\worker.js          the accounts and map sharing server           -> a Cloudflare Worker   (https://__API_HOST__)
  setup\schema.sql         the account database layout                   -> a Cloudflare D1 database
  setup\cors.json          the CORS rule for the data bucket

Accounts use an e-mail address and a password. New accounts must confirm their address by e-mail, and a forgotten password is reset
by e-mail. The e-mails come from __FROM_EMAIL__ and are sent by Cloudflare Email Service (a beta product that needs the Workers Paid
plan, about $5 a month; the docs list 3,000 e-mails a month included, then $0.35 per 1,000).

=====================================================================================================
PART A. ONE-TIME SETUP IN THE CLOUDFLARE DASHBOARD  (your domain must already be "Active" on Cloudflare)
=====================================================================================================

A0. Upgrade to Workers Paid
  Dashboard -> Workers & Pages -> Plans -> choose Workers Paid. (Needed for sending e-mail to your testers, and for the CPU the
  password hashing uses.)

A1. The public data bucket
  1. Dashboard -> R2 Object Storage -> Create bucket -> name: __DATA_BUCKET__  -> Create.
  2. Open the bucket -> Settings -> Custom Domains -> Connect Domain -> __DATA_HOST__ -> Continue -> Connect.
     (wait until it says Active)
  3. Same Settings page -> CORS Policy -> Add CORS policy -> choose the JSON tab, delete what is there and paste the whole
     contents of setup\cors.json -> Save.
     (If the editor shows a differently shaped example, keep its shape and use these values: origins __ORIGINS__;
      methods GET and HEAD; allowed headers range, if-none-match, if-modified-since; exposed headers content-range,
      content-length, etag; max age 86400.)
  4. Do NOT turn on the "r2.dev" public URL. The custom domain is the only way in.

A2. The private maps bucket (saved maps live here; nobody can reach it except the accounts worker)
  1. R2 Object Storage -> Create bucket -> name: __MAPS_BUCKET__ -> Create. Add no custom domain and no public access.

A3. An upload key for rclone
  1. R2 Object Storage -> API -> Manage API Tokens (or "Manage R2 API Tokens") -> Create API token.
  2. Permissions: Object Read & Write. Apply to specific bucket only: __DATA_BUCKET__.  Create.
  3. Copy the Access Key ID, the Secret Access Key and the endpoint (https://<account id>.r2.cloudflarestorage.com).
     Keep them private. Do not paste them in chat or into any file in the project.

A4. The accounts database
  1. Dashboard -> Storage & Databases -> D1 SQL Database -> Create database -> name: civitas -> Create.
  2. Open it -> Console tab -> paste the whole contents of setup\schema.sql -> Execute.
     (If the console only takes one statement at a time, run the CREATE statements one by one.)
  If you already made tables from an earlier version of this script, delete that D1 database and make a new one: the tables changed
  (e-mail addresses instead of usernames, private maps, e-mail links).

A5. The e-mail sending domain
  1. Dashboard -> Compute -> Email Service -> Email Sending -> Onboard Domain.
  2. Choose __DOMAIN__ -> look over the DNS records it will add (SPF, DKIM, bounce handling, and a DMARC record if you have none) -> Done.
  3. Wait 5-15 minutes (it can take longer), then check Email Sending -> Settings: the DNS records should show as verified.
  The server sends from __FROM_EMAIL__ (no mailbox is needed for that address).

A6. The accounts server (a Worker)
  1. Dashboard -> Workers & Pages -> Create -> Create Worker -> name: civitas-api -> Deploy (the sample code is fine for now).
  2. Click "Edit code", select everything in the editor, delete it, paste the whole contents of setup\worker.js, click Deploy.
  3. Worker -> Settings -> Bindings -> Add. Three bindings, with these exact variable names:
        D1 database        variable name  DB     -> database civitas
        R2 bucket          variable name  MAPS   -> bucket __MAPS_BUCKET__
        Email (a "Send Email" / "Email Service" binding)   variable name  EMAIL
     Deploy after adding them.
     NOTE: I could not confirm from Cloudflare's docs where the e-mail binding is added in the dashboard (the docs only show a
     wrangler config line:  "send_email": [{ "name": "EMAIL" }] ). Look for it in the Add binding list. If it is not there, tell me:
     I can add a wrangler config to the setup folder and you deploy with the command line instead.
  4. Worker -> Settings -> Domains & Routes -> Add -> Custom domain -> __API_HOST__ -> Add domain.
  5. Check it: open https://__API_HOST__/ in a browser. You should see {"ok":true}.
  If signing up fails with "Error 1102" or "exceeded CPU", the Worker is still on the free plan: see A0.

A7. The website page
  1. Dashboard -> Workers & Pages -> Create -> Pages -> Upload assets -> project name: civitas -> Create project.
  2. Drag the folder __OUT__\site into the upload box (the folder, which contains index.html) -> Deploy site.
  3. Pages project -> Custom domains -> Set up a custom domain -> __DOMAIN__ -> Continue -> Activate.
     (Optional: also add www.__DOMAIN__.)

=====================================================================================================
PART B. UPLOAD THE STATE DATA WITH RCLONE  (first time, and again whenever a state changes)
=====================================================================================================

B1. Tell rclone about R2 (once). In PowerShell:
        rclone config
     n (new remote) -> name: r2 -> Storage: s3 -> provider: Cloudflare -> env_auth: false
     -> access_key_id and secret_access_key from A3 -> region: auto (or press Enter) -> endpoint: your R2 endpoint from A3
     -> leave the rest at the defaults -> yes -> quit.
     Test it:        rclone lsd r2:

B2. Upload the packs (the big files; this takes a while the first time):
        rclone copy "__DATA_OUT__" r2:__DATA_BUCKET__ --include "*.pack" --header-upload "Cache-Control: public, max-age=31536000, immutable" --s3-no-check-bucket --s3-chunk-size 64M --transfers 4 --progress

B3. Upload the indexes (small; always do this after the packs):
        rclone copy "__DATA_OUT__" r2:__DATA_BUCKET__ --include "*.index.json" --header-upload "Cache-Control: no-cache" --s3-no-check-bucket --progress

B4. Check:   rclone ls r2:__DATA_BUCKET__ --max-depth 1     (one .pack and one .index.json per state)
     and open https://__DATA_HOST__/GA.index.json in a browser (any state key you built): you should see JSON.

=====================================================================================================
PART C. TEST
=====================================================================================================
  1. Open https://__DOMAIN__ and pick a state. The map should load. (If nothing loads: press F12 -> Console/Network and look for
     red errors. A CORS error means A1 step 3 is not right. A 404 on a .index.json means B3 was not done.)
  2. Click "Log in / Sign up" -> Create an account with a real address -> the confirmation e-mail should arrive within a minute
     (look in spam too) -> open its link -> you land on the site with a "confirmed" message -> log in.
  3. Make a map -> Save. In the home list it gets "Make public" and (once public) "Copy link". The link looks like
     https://__DOMAIN__/#map=1 . Open it in a private window: a private map says it cannot be found, a public map opens read-only.
  4. Try "Forgot password?" on the login window: the e-mail link opens the site with a "Choose a new password" window.

=====================================================================================================
PART D. UPDATING LATER
=====================================================================================================
  * Changed one state's data:  run build_all.py for it, then
        & "C:\Users\danny\anaconda3\python.exe" build_website.py --domain __DOMAIN__ --only GA
     then repeat B2 and B3. Nothing else changes: the page already points at "GA.index.json", which now names the new pack.
     (Old packs stay in the bucket until you delete them: rclone delete r2:__DATA_BUCKET__ --include "GA.*.pack" --exclude "GA.<newest id>.pack")
  * Changed the app itself (build_all.py): run build_all.py, then  & "C:\Users\danny\anaconda3\python.exe" build_website.py --domain __DOMAIN__
     then upload the site folder again. With the command line (once: "npx wrangler login"), from the NewWebsite folder:
        npx wrangler deploy
     (it reads wrangler.toml, which this script writes next to the site folder).
  * Changed the accounts server: run this script again and paste the new setup\worker.js into the Worker (A6 step 2).
  Without --only, every state is checked; states whose data did not change are skipped and not repacked.

PRIVACY AND LIMITS
  * Saved maps are private until the owner presses "Make public". A public map can be opened by anyone who has its number, and
    numbers are sequential (1, 2, 3, ...), so anyone can count through them: public means public.
  * Accounts store an e-mail address and a salted password hash (never the password). Deleting an account deletes its maps.
  * Each account can hold up to 60 maps and about 150 MB; one map up to about 8 MB compressed.
  * Sign-up, login and e-mail requests are rate limited per IP address and per e-mail address.
'''


def write_setup(cfg, keys):
    os.makedirs(SETUP_OUT, exist_ok=True)
    origins = cfg["origins"]
    worker = WORKER_JS.replace("__ALLOWED_ORIGINS__", json.dumps(origins)).replace("__FROM_EMAIL__", json.dumps(cfg["from_email"]))
    cors = [{"AllowedOrigins": origins, "AllowedMethods": ["GET", "HEAD"], "AllowedHeaders": ["range", "if-none-match", "if-modified-since"],
             "ExposeHeaders": ["content-range", "content-length", "etag"], "MaxAgeSeconds": 86400}]
    text = (INSTRUCTIONS.replace("__DOMAIN__", cfg["domain"]).replace("__DATA_HOST__", cfg["data_host"]).replace("__API_HOST__", cfg["api_host"])
            .replace("__DATA_BUCKET__", DATA_BUCKET).replace("__MAPS_BUCKET__", MAPS_BUCKET).replace("__OUT__", OUT_DIR)
            .replace("__DATA_OUT__", DATA_OUT).replace("__FROM_EMAIL__", cfg["from_email"]).replace("__ORIGINS__", ", ".join(origins)).replace("__WHEN__", time.strftime("%Y-%m-%d %H:%M")))
    # The D1 console reports "No SQL statements detected" when comments are pasted, so the file it gets has none.
    schema = "\n".join(line for line in SCHEMA_SQL.splitlines() if line.strip() and not line.lstrip().startswith("--")) + "\n"
    # Lets `npx wrangler deploy` (run in NewWebsite) upload the site folder as a new version of the static site Worker, keeping its address.
    toml = ('name = "%s"\ncompatibility_date = "%s"\nroutes = [\n  { pattern = "%s", custom_domain = true }\n]\n\n[assets]\ndirectory = "./site"\n'
            % (cfg["site_name"], time.strftime("%Y-%m-%d"), cfg["domain"]))
    with open(os.path.join(OUT_DIR, "wrangler.toml"), "w", encoding="utf-8", newline="\n") as f:
        f.write(toml)
    for name, content in (("worker.js", worker.lstrip("\n")), ("schema.sql", schema), ("cors.json", json.dumps(cors, indent=2) + "\n"),
                          ("UPLOAD-INSTRUCTIONS.txt", text)):
        with open(os.path.join(SETUP_OUT, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(content)


def parse_args(argv):
    ap = argparse.ArgumentParser(description="Builds the Civitas website into the NewWebsite folder.")
    ap.add_argument("--domain", required=True, help="the website's address, for example example.com")
    ap.add_argument("--data-host", help="host name for the state data (default data.<domain>)")
    ap.add_argument("--api-host", help="host name for the accounts server (default api.<domain>)")
    ap.add_argument("--from-email", help="address the account e-mails are sent from (default no-reply@<domain>; must be on a domain onboarded in Email Service)")
    ap.add_argument("--site-name", default="civitas-site", help="name of the Cloudflare project that serves the page (default civitas-site)")
    ap.add_argument("--extra-origin", action="append", default=[], help="another origin allowed to use the data and accounts (repeatable)")
    ap.add_argument("--only", help="comma-separated state keys to pack, for example GA,FL-BG")
    ap.add_argument("--no-packs", action="store_true", help="skip packing the state data")
    args = ap.parse_args(argv)
    domain = re.sub(r"^https?://", "", args.domain.strip().lower()).strip("/")
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", domain):
        raise SystemExit("--domain should look like example.com (no https://, no path)")
    cfg = {
        "domain": domain,
        "data_host": args.data_host or "data." + domain,
        "api_host": args.api_host or "api." + domain,
        "from_email": (args.from_email or "no-reply@" + domain).strip(),
        "site_name": args.site_name.strip(),
    }
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]{2,}", cfg["from_email"]):
        raise SystemExit("--from-email should look like no-reply@example.com")
    cfg["data_base"] = "https://%s/" % cfg["data_host"]
    cfg["api_base"] = "https://%s" % cfg["api_host"]
    origins = ["https://" + domain, "https://www." + domain] + [o.rstrip("/") for o in args.extra_origin]
    cfg["origins"] = list(dict.fromkeys(origins))
    cfg["only"] = {k.strip() for k in args.only.split(",") if k.strip()} if args.only else None
    cfg["no_packs"] = args.no_packs
    return cfg


def main():
    cfg = parse_args(sys.argv[1:])
    t0 = time.time()
    if not os.path.exists(PAGE_PATH):
        raise SystemExit("\n%s does not exist. Run build_all.py first.\n" % PAGE_PATH)
    with open(PAGE_PATH, "r", encoding="utf-8", newline="") as f:
        html = f.read()
    keys = find_state_keys(html)
    print("States in the page: %s" % ", ".join(keys))
    if cfg["only"]:
        unknown = sorted(cfg["only"] - set(keys))
        if unknown:
            raise SystemExit("--only names states that are not in the page: %s" % ", ".join(unknown))

    page = patch_page(html, cfg, keys)
    os.makedirs(SITE_OUT, exist_ok=True)
    with open(os.path.join(SITE_OUT, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(page)
    print("wrote site/index.html (%.1f KB)" % (len(page.encode("utf-8")) / 1024.0))

    write_setup(cfg, keys)
    print("wrote setup/worker.js, schema.sql, cors.json, UPLOAD-INSTRUCTIONS.txt")

    if cfg["no_packs"]:
        print("skipped the state packs (--no-packs)")
    else:
        print("packing state data:")
        built, skipped = build_packs(keys, cfg["only"])
        print("packs: %d built, %d unchanged" % (built, skipped))
    print("done in %.1fs. Next: open %s and follow the instructions." % (time.time() - t0, os.path.join(SETUP_OUT, "UPLOAD-INSTRUCTIONS.txt")))


if __name__ == "__main__":
    main()
