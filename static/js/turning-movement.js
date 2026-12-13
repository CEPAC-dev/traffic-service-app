/* Turning-movement studies: the intersection diagram plus the behaviour of the entry form and the result page.
   Plain browser JavaScript, no libraries. */
(function () {
  'use strict';
  var NS = 'http://www.w3.org/2000/svg';
  var C = 200, ROAD = 34, LANE = 17, REACH = 128, LABEL_AT = 172;
  var STEP_KIND = ['u_turn', 'right', 'through', 'left'];   // by (to - from) mod 4, traffic driving on the right
  var KIND_LABEL = {u_turn: 'U-turn', left: 'Left', through: 'Through', right: 'Right'};
  // Legs are numbered counter-clockwise. Four legs: 0 = right side of the drawing, 1 = top, 2 = left, 3 = bottom.
  // Three legs (a T): 0 = right, 1 = left, 2 = bottom, the side road.
  var U4 = [[1, 0], [0, -1], [-1, 0], [0, 1]], U3 = [[1, 0], [-1, 0], [0, 1]];
  function geometry(n) {
    var U = n === 3 ? U3 : U4;
    // RIGHT: the right-hand side of a vehicle driving towards the centre
    return {n: U.length, U: U, RIGHT: U.map(function (u) { return [u[1], -u[0]]; })};
  }
  // Left, through, right or U-turn for a vehicle that comes in on leg f and leaves on leg t.
  function turnKind(g, f, t) {
    if (f === t) return 'u_turn';
    var a = [-g.U[f][0], -g.U[f][1]], e = g.U[t];
    if (a[0] * e[0] + a[1] * e[1] > 0.5) return 'through';
    return a[0] * e[1] - a[1] * e[0] > 0 ? 'right' : 'left';
  }

  function el(name, attrs, parent) {
    var node = document.createElementNS(NS, name);
    Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
    if (parent) parent.appendChild(node);
    return node;
  }
  function num(v) { var n = typeof v === 'number' ? v : parseFloat(String(v == null ? '' : v).replace(/,/g, '')); return isFinite(n) ? n : null; }
  function fmt(n) { return n == null ? '' : Math.round(n).toLocaleString('en-US'); }
  function short(s, n) { s = String(s || ''); return s.length > n ? s.slice(0, n - 1) + '…' : s; }
  function inPoint(g, i, r) { return [C + r * g.U[i][0] + LANE * g.RIGHT[i][0], C + r * g.U[i][1] + LANE * g.RIGHT[i][1]]; }
  function outPoint(g, i, r) { return [C + r * g.U[i][0] - LANE * g.RIGHT[i][0], C + r * g.U[i][1] - LANE * g.RIGHT[i][1]]; }
  function pt(p) { return p[0].toFixed(1) + ' ' + p[1].toFixed(1); }

  function arrowHead(parent, tip, dir, size, cls) {
    var len = Math.hypot(dir[0], dir[1]) || 1, d = [dir[0] / len, dir[1] / len], n = [-d[1], d[0]];
    var a = [tip[0] - d[0] * size + n[0] * size * 0.6, tip[1] - d[1] * size + n[1] * size * 0.6];
    var b = [tip[0] - d[0] * size - n[0] * size * 0.6, tip[1] - d[1] * size - n[1] * size * 0.6];
    el('polygon', {points: pt(tip) + ',' + pt(a) + ',' + pt(b), 'class': 'tm-arrow ' + cls}, parent);
  }

  /* Draws the intersection.
     d = {legs: [3 or 4 names], inflows, outflows,
          movements: null | [{u_turn,left,through,right} x4]   four legs, counts per turn type
          matrix:    null | [[from leg x to leg]]               any leg count, counts per movement,
          hint: text shown when there is nothing to draw yet, animate: bool}                                   */
  function render(svg, d) {
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var legs = d.legs || ['1', '2', '3', '4'], ins = (d.inflows || []).map(num), outs = (d.outflows || []).map(num);
    var g = geometry(legs.length), n = g.n;
    svg.setAttribute('viewBox', n === 3 ? '0 80 400 400' : '0 0 400 400');   // a T has nothing above the through road
    el('rect', {x: 0, y: C - ROAD, width: 400, height: ROAD * 2, 'class': 'tm-road'}, svg);
    el('rect', {x: C - ROAD, y: n === 3 ? C : 0, width: ROAD * 2, height: n === 3 ? 400 - C : 400, 'class': 'tm-road'}, svg);
    for (var i = 0; i < n; i++) {
      var a = [C + g.U[i][0] * (REACH + 10), C + g.U[i][1] * (REACH + 10)], b = [C + g.U[i][0] * (ROAD + 6), C + g.U[i][1] * (ROAD + 6)];
      el('path', {d: 'M' + pt(a) + 'L' + pt(b), 'class': 'tm-center'}, svg);
    }
    var moves = d.matrix || d.movements, drew = false, flows = [];
    if (moves) {
      for (var f = 0; f < n; f++) for (var t = 0; t < n; t++) {
        var kind = d.matrix ? turnKind(g, f, t) : STEP_KIND[(t - f + 4) % 4];
        var v = d.matrix ? num(moves[f] && moves[f][t]) : num(moves[f] && moves[f][kind]);
        if (v > 0) flows.push({from: f, to: t, kind: kind, v: v});
      }
      var vmax = Math.max.apply(null, flows.map(function (x) { return x.v; }).concat([1]));
      flows.sort(function (p, q) { return q.v - p.v; }).forEach(function (fl) {
        var w = 2 + 15 * fl.v / vmax, s = inPoint(g, fl.from, REACH), e = outPoint(g, fl.to, REACH), c1, c2;
        if (fl.from === fl.to) { c1 = inPoint(g, fl.from, 78); c2 = outPoint(g, fl.from, 78); }
        else { c1 = inPoint(g, fl.from, REACH * 0.45); c2 = outPoint(g, fl.to, REACH * 0.45); }
        var path = el('path', {d: 'M' + pt(s) + 'C' + pt(c1) + ',' + pt(c2) + ',' + pt(e), pathLength: 1,
          'class': 'tm-flow tm-f-' + fl.kind, 'stroke-width': w.toFixed(1)}, svg);
        el('title', {}, path).textContent = legs[fl.from] + ' to ' + legs[fl.to] + ' (' + KIND_LABEL[fl.kind] + '): ' + fmt(fl.v) + ' vehicles';
        arrowHead(svg, e, [e[0] - c2[0], e[1] - c2[1]], Math.max(7, w * 0.55), 'tm-a-' + fl.kind);
        drew = true;
      });
    } else {
      var vals = ins.concat(outs).filter(function (x) { return x != null && x > 0; });
      var top = Math.max.apply(null, vals.concat([1]));
      for (var k = 0; k < n; k++) {
        [['in', ins[k], inPoint(g, k, REACH), inPoint(g, k, ROAD + 10)], ['out', outs[k], outPoint(g, k, ROAD + 10), outPoint(g, k, REACH)]].forEach(function (bar) {
          if (!(bar[1] > 0)) return;
          var w = 4 + 14 * bar[1] / top;
          el('path', {d: 'M' + pt(bar[2]) + 'L' + pt(bar[3]), 'class': 'tm-flow tm-f-' + bar[0], 'stroke-width': w.toFixed(1)}, svg);
          arrowHead(svg, bar[3], [bar[3][0] - bar[2][0], bar[3][1] - bar[2][1]], Math.max(7, w * 0.55), 'tm-a-' + bar[0]);
          drew = true;
        });
      }
    }
    for (var m = 0; m < n; m++) {
      var x = C + g.U[m][0] * LABEL_AT, y = C + g.U[m][1] * LABEL_AT;
      var grp = el('g', {'text-anchor': 'middle'}, svg);
      el('text', {x: x, y: y - 6, 'class': 'tm-leg-name'}, grp).textContent = short(legs[m], 9);
      el('text', {x: x, y: y + 9, 'class': 'tm-leg-num'}, grp).textContent = ins[m] != null ? 'in ' + fmt(ins[m]) : '';
      el('text', {x: x, y: y + 22, 'class': 'tm-leg-num'}, grp).textContent = outs[m] != null ? 'out ' + fmt(outs[m]) : '';
    }
    if (!drew && d.hint) el('text', {x: C, y: C + 5, 'text-anchor': 'middle', 'class': 'tm-hint-text'}, svg).textContent = d.hint;
    svg.setAttribute('aria-label', (moves ? 'Turning movements' : 'Vehicles entering and leaving') + ' at the intersection of ' +
      legs.join(', ') + (d.label ? ', ' + d.label : ''));
    if (d.animate) { svg.classList.add('tm-draw'); window.setTimeout(function () { svg.classList.remove('tm-draw'); }, 1800); }
  }
  window.TMDiagram = {render: render};

  /* ------------------------------------------------------------------ result page */
  function initView(dataNode) {
    var data = JSON.parse(dataNode.textContent), svg = document.getElementById('tmStage');
    var sections = [].slice.call(document.querySelectorAll('[data-period]')), tabs = document.getElementById('tmTabs');
    var caption = document.getElementById('tmStageLabel'), first = true;
    function show(k) {
      var p = data.periods[k];
      sections.forEach(function (s) { s.hidden = Number(s.getAttribute('data-period')) !== k; });
      if (tabs) [].slice.call(tabs.children).forEach(function (b, i) { b.setAttribute('aria-selected', String(i === k)); });
      if (caption) caption.textContent = p.label;
      if (svg) render(svg, {legs: data.legs, inflows: p.inflows, outflows: p.outflows, movements: p.movements, matrix: p.matrix, label: p.label, animate: first});
      first = false;
    }
    if (tabs && data.periods.length > 1) {
      data.periods.forEach(function (p, k) {
        var b = document.createElement('button');
        b.type = 'button'; b.className = 'tm-seg-item'; b.setAttribute('role', 'tab');
        b.textContent = p.label; b.addEventListener('click', function () { show(k); }); tabs.appendChild(b);
      });
    } else if (tabs) { tabs.hidden = true; }
    show(0);
  }

  /* ------------------------------------------------------------------ entry form */
  function initForm(form) {
    var periods = document.getElementById('tmPeriods'), tpl = document.getElementById('tmPeriodTemplate');
    var svg = document.getElementById('tmStage'), caption = document.getElementById('tmStageLabel');
    var active = periods.querySelector('.tm-period'), next = 0, legCount = Number(form.getAttribute('data-legs')) || 4;
    var indexes = []; for (var q = 0; q < legCount; q++) indexes.push(q);
    [].forEach.call(periods.querySelectorAll('.tm-period'), function (p) { next = Math.max(next, Number(p.getAttribute('data-k')) + 1); });

    function legNames() { return indexes.map(function (i) { var f = form.elements['leg_name_' + i]; return (f && f.value.trim()) || String(i + 1); }); }
    function values(p, prefix) { var k = p.getAttribute('data-k'); return indexes.map(function (i) { return form.elements[prefix + '_' + k + '_' + i].value; }); }
    function sum(list) { var t = 0, any = false; list.forEach(function (v) { var n = num(v); if (n != null) { t += n; any = true; } }); return any ? t : null; }
    function refresh() {
      var names = legNames();
      [].forEach.call(document.querySelectorAll('.tm-legname'), function (c) { c.textContent = names[Number(c.getAttribute('data-i'))]; });
      [].forEach.call(periods.querySelectorAll('.tm-period'), function (p) {
        var a = sum(values(p, 'in')), b = sum(values(p, 'out'));
        p.querySelector('[data-total-in]').textContent = a == null ? '' : fmt(a);
        p.querySelector('[data-total-out]').textContent = b == null ? '' : fmt(b);
        p.classList.toggle('is-active', p === active);
      });
      if (!active) return;
      var label = form.elements['period_label_' + active.getAttribute('data-k')].value.trim();
      if (caption) caption.textContent = label || 'This period';
      if (svg) render(svg, {legs: names, inflows: values(active, 'in'), outflows: values(active, 'out'), movements: null,
        label: label, hint: 'Enter the counts to see them here'});
    }
    form.addEventListener('input', refresh);
    form.addEventListener('focusin', function (e) { var p = e.target.closest && e.target.closest('.tm-period'); if (p && p !== active) { active = p; refresh(); } });

    // Enter moves down the column instead of sending the form, like a spreadsheet.
    form.addEventListener('keydown', function (e) {
      if (e.key !== 'Enter' || !e.target.matches || !e.target.matches('.tm-counts input')) return;
      e.preventDefault();
      var all = [].slice.call(form.querySelectorAll('.tm-counts input')), i = all.indexOf(e.target), col = e.target.name.split('_')[0];
      var nextInput = all.slice(i + 1).filter(function (x) { return x.name.split('_')[0] === col; })[0] ||
                      all.slice(i + 1)[0];
      if (nextInput) { nextInput.focus(); nextInput.select(); }
    });

    document.getElementById('tmAdd').addEventListener('click', function () {
      if (periods.querySelectorAll('.tm-period').length >= 24) { alert('A study can have at most 24 periods.'); return; }
      var holder = document.createElement('div');
      holder.innerHTML = tpl.innerHTML.split('__K__').join(String(next++));
      var fresh = holder.firstElementChild; periods.appendChild(fresh); active = fresh;
      fresh.querySelector('input[name^="period_label_"]').focus(); refresh();
    });
    periods.addEventListener('click', function (e) {
      if (!e.target.hasAttribute('data-remove')) return;
      var all = periods.querySelectorAll('.tm-period');
      if (all.length <= 1) { alert('A study needs at least one period.'); return; }
      var gone = e.target.closest('.tm-period'); if (gone === active) active = all[0] === gone ? all[1] : all[0];
      gone.remove(); refresh();
    });
    var custom = document.getElementById('tmClasses');
    if (custom) [].forEach.call(form.querySelectorAll('input[name=preset]'), function (r) {
      r.addEventListener('change', function () { custom.classList.toggle('on', form.elements.preset.value === 'custom'); });
    });
    refresh();
  }

  /* ------------------------------------------------------------------ printable report */
  function initReport(dataNode) {
    var data = JSON.parse(dataNode.textContent);
    [].forEach.call(document.querySelectorAll('[data-period-svg]'), function (svg) {
      var p = data.periods[Number(svg.getAttribute('data-period-svg'))];
      render(svg, {legs: data.legs, inflows: p.inflows, outflows: p.outflows, movements: p.movements, matrix: p.matrix, label: p.label});
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    var data = document.getElementById('tm-data'), form = document.getElementById('tmForm');
    if (form) initForm(form); else if (data && document.getElementById('tmReport')) initReport(data); else if (data) initView(data);
  });
})();
