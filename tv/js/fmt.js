/* Pure formatting helpers (unit-tested). */
(function (root) {
  'use strict';
  function pad(n) { return (n < 10 ? '0' : '') + n; }
  var F = {
    clock: function (s) { s = Math.max(0, Math.floor(s || 0)); var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60; return (h ? h + ':' + pad(m) : m) + ':' + pad(x); },
    // minutes -> "1 h 41 min" / "45 min"
    mins: function (m) { m = Math.round(m || 0); if (m <= 0) return ''; var h = Math.floor(m / 60), r = m % 60; return h ? h + ' h' + (r ? ' ' + r + ' min' : '') : r + ' min'; },
    left: function (dur, pos) { var m = Math.max(1, Math.round(((dur || 0) - (pos || 0)) / 60)); return F.mins(m); },
    se: function (s, e) { return 'S' + s + ' E' + e; },
    // bytes/s -> "33 MB/s" / "850 KB/s"
    speed: function (b) { b = +b || 0; return b >= 1048576 ? (b / 1048576).toFixed(b >= 10485760 ? 0 : 1) + ' MB/s' : Math.max(1, Math.round(b / 1024)) + ' KB/s'; },
    // seconds until done -> "sub 1 min" / "12 min" / "1 h 5 min"; unknown -> ''
    eta: function (s) { if (s == null || s < 0 || s >= 8640000) return ''; return s < 60 ? '< 1 min' : F.mins(Math.ceil(s / 60)); },
    gb: function (b) { return (b / 1073741824).toFixed(1) + ' GB'; },
    years: function (a, b) { return b && b !== a ? a + '–' + b : String(a || ''); }
  };
  if (typeof module !== 'undefined') module.exports = F; else (root.BF = root.BF || {}).fmt = F;
})(typeof window !== 'undefined' ? window : global);
