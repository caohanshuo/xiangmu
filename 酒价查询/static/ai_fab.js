/* ============================================================
 * 浮动 AI 助手气泡 —— 可拖动 + 点击开合
 * 设计要点：
 *  1) 用 Pointer 事件统一鼠标 / 触摸，拖动平滑；
 *  2) 拖动阈值内视为「点击」→ 调用全局 toggleAI() 开合面板；
 *  3) 落点强制避开水滴状底部导航（绝不压住「我的」按钮），
 *     即使被拖到最下也只会吸附在导航栏上方；
 *  4) 位置持久化到 localStorage，刷新/重进保持。
 * 仅客户端页面存在 #aiFab，其它页面(后台/配送)自动 no-op。
 * ============================================================ */
(function () {
  'use strict';

  function init() {
    var fab = document.getElementById('aiFab');
    if (!fab) return;                       // 后台/配送端没有气泡，直接退出
    var KEY = 'aiFabPos';
    var TH = 6;                             // 拖动阈值(px)，小于则判定为点击

    // 底部导航占据的高度（气泡再往下就挡住「我的」了）
    function navZone() {
      var nav = document.querySelector('.bottom-nav');
      var h = nav ? nav.offsetHeight : 64;
      try {
        var sab = getComputedStyle(document.body).getPropertyValue('padding-bottom');
        // 仅作兜底，safe-area 已含在 nav 高度内，这里不再叠加
      } catch (e) {}
      return h;
    }
    function clamp(x, min, max) { return Math.max(min, Math.min(x, max)); }

    function applyPos(left, top) {
      fab.style.left = left + 'px';
      fab.style.top = top + 'px';
      fab.style.right = 'auto';
      fab.style.bottom = 'auto';
    }
    function currentPos() {
      var r = fab.getBoundingClientRect();
      return { left: r.left, top: r.top };
    }
    // 约束到可视区，且底部留出整条导航栏高度——永不遮挡「个人」入口
    function boundPos(left, top) {
      var w = fab.offsetWidth, h = fab.offsetHeight;
      var maxX = window.innerWidth - w - 8;
      var maxY = window.innerHeight - navZone() - h - 8;
      var minY = 8;
      return {
        left: clamp(left, 8, Math.max(8, maxX)),
        top: clamp(top, minY, Math.max(minY, maxY))
      };
    }
    function savePos() {
      var p = currentPos();
      try { localStorage.setItem(KEY, p.left + '|' + p.top); } catch (e) {}
    }
    function restore() {
      try {
        var s = localStorage.getItem(KEY);
        if (s && s.indexOf('|') > 0) {
          var a = s.split('|');
          var b = boundPos(parseFloat(a[0]), parseFloat(a[1]));
          applyPos(b.left, b.top);
        }
      } catch (e) {}
    }
    restore();

    var dragging = false, moved = false, sx = 0, sy = 0, ox = 0, oy = 0;

    fab.addEventListener('pointerdown', function (e) {
      dragging = true; moved = false;
      try { fab.setPointerCapture(e.pointerId); } catch (_) {}
      sx = e.clientX; sy = e.clientY;
      var p = currentPos(); ox = p.left; oy = p.top;
      fab.classList.add('dragging');
      e.preventDefault();                    // 阻止长按选中/右键菜单干扰拖动
    });

    fab.addEventListener('pointermove', function (e) {
      if (!dragging) return;
      var dx = e.clientX - sx, dy = e.clientY - sy;
      if (Math.abs(dx) > TH || Math.abs(dy) > TH) moved = true;
      var b = boundPos(ox + dx, oy + dy);
      applyPos(b.left, b.top);
    });

    function end(e) {
      if (!dragging) return;
      dragging = false;
      fab.classList.remove('dragging');
      try { fab.releasePointerCapture(e.pointerId); } catch (_) {}
      if (moved) {
        savePos();                           // 拖动结束 → 记住位置
      } else if (typeof toggleAI === 'function') {
        toggleAI();                          // 视为点击 → 开合面板
      }
    }
    fab.addEventListener('pointerup', end);
    fab.addEventListener('pointercancel', end);

    // 旋转 / 键盘弹出等视口变化后，把气泡重新约束回安全区
    window.addEventListener('resize', function () {
      if (fab.style.left) {
        var p = currentPos(), b = boundPos(p.left, p.top);
        applyPos(b.left, b.top);
      }
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
