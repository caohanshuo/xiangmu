/* Shared nationwide address picker. The original input remains the form value
 * and an editable fallback for old addresses or newly adjusted districts. */
(function () {
  'use strict';
  const inputs = document.querySelectorAll('input[data-region]');
  if (!inputs.length) return;
  fetch('/static/regions.json?v=1').then(r => {
    if (!r.ok) throw new Error('Address data unavailable');
    return r.json();
  }).then(regions => inputs.forEach(input => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;margin-bottom:8px;';
    const selects = ['省 / 自治区 / 直辖市', '市 / 地区', '区 / 县'].map(label => {
      const select = document.createElement('select');
      select.setAttribute('aria-label', label);
      select.style.cssText = 'flex:1 1 110px;min-width:0;width:auto;';
      row.appendChild(select);
      return select;
    });
    const [province, city, district] = selects;
    function options(select, values, label) {
      select.replaceChildren(new Option(label, ''));
      values.forEach(value => select.add(new Option(value, value)));
      select.disabled = !values.length;
    }
    function cities() {
      options(city, Object.keys(regions[province.value] || {}), '请选择市 / 地区');
      options(district, [], '请选择区 / 县');
    }
    function districts() {
      options(district, (regions[province.value] || {})[city.value] || [], '请选择区 / 县');
    }
    function sync() {
      const parts = input.value.split(' / ');
      province.value = regions[parts[0]] ? parts[0] : '';
      cities();
      if (parts.length > 1) city.value = parts[1];
      districts();
      if (parts.length > 2) district.value = parts[2];
    }
    function save() {
      input.value = selects.map(s => s.value).filter(Boolean).join(' / ');
      input.dispatchEvent(new Event('change', {bubbles: true}));
    }
    options(province, Object.keys(regions), '请选择省级地区');
    province.addEventListener('change', () => { cities(); save(); });
    city.addEventListener('change', () => { districts(); save(); });
    district.addEventListener('change', save);
    input.addEventListener('change', sync);
    input.addEventListener('input', sync);
    input.before(row);
    sync();
    if (input.form) input.form.addEventListener('reset', () => setTimeout(sync, 0));
  })).catch(() => {
    inputs.forEach(input => { input.placeholder = '请手动填写省、市、区县'; });
  });
})();
