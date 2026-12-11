const $ = id => document.getElementById(id);
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let user = null, shops = [], orders = [], vendorTimer = null, vendorSocket = null;

function toast(message, error = false) {
  const node = $('toast'); node.textContent = message; node.classList.toggle('error', error);
  node.classList.remove('hidden'); clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.add('hidden'), 5000);
}
async function api(path, options = {}) {
  const response = await fetch(path, {credentials:'same-origin', ...options,
    headers: {'Content-Type':'application/json', ...(options.headers || {})}});
  let data; try { data = await response.json(); } catch { data = {}; }
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${response.status})`);
  return data;
}
const post = (path, data) => api(path, {method:'POST', body:JSON.stringify(data)});
const put = (path, data) => api(path, {method:'PUT', body:JSON.stringify(data)});
function istDate() {
  const parts = new Intl.DateTimeFormat('en-GB', {timeZone:'Asia/Kolkata',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date());
  const p = Object.fromEntries(parts.map(x => [x.type,x.value])); return `${p.year}-${p.month}-${p.day}`;
}
function clockLabel(value) {
  const [h,m] = value.split(':').map(Number); return `${h % 12 || 12}${m ? ':' + String(m).padStart(2,'0') : ''} ${h < 12 ? 'AM' : 'PM'}`;
}
async function loadSchedule() {
  const s = await api('/api/schedule');
  document.querySelectorAll('.grocery-cutoff-label').forEach(x => x.textContent = clockLabel(s.grocery_cutoff));
  document.querySelectorAll('.food-cutoff-label').forEach(x => x.textContent = clockLabel(s.food_cutoff));
}
function formValues(form) { return Object.fromEntries(new FormData(form).entries()); }
function show(section) {
  ['auth','student','vendor','operator'].forEach(id => $(id).classList.toggle('hidden', id !== section));
  $('logout').classList.toggle('hidden', section === 'auth');
}
function formatTime() {
  $('clock').textContent = new Intl.DateTimeFormat('en-IN', {timeZone:'Asia/Kolkata',hour:'numeric',minute:'2-digit',hour12:true}).format(new Date()) + ' IST';
}
function selectTab(tab) {
  document.querySelectorAll('.tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  ['grocery','food','orders'].forEach(id => $('tab-' + id).classList.toggle('hidden', id !== tab));
  if (tab === 'orders') loadOrders();
}
function shopOptions(kind, optional = false) {
  return (optional ? '<option value="">Any grocery partner</option>' : '<option value="">Choose a restaurant</option>') +
    shops.filter(s => s.kind === kind).map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
}
function addGroceryLine() {
  const node = document.createElement('div'); node.className = 'grocery-line';
  node.innerHTML = `<label>Item<input class="item-name" required placeholder="e.g. guava"></label>
    <label>Quantity<input class="item-quantity" required placeholder="e.g. 2 kg"></label>
    <label>Est. grams<input class="item-grams" type="number" min="1" max="100000" required value="1000"></label>
    <label>Specific shop<select class="item-shop">${shopOptions('grocery', true)}</select></label>
    <button type="button" class="secondary remove-line">Remove</button>`;
  node.querySelector('.remove-line').onclick = () => { if ($('grocery-lines').children.length > 1) node.remove(); };
  $('grocery-lines').append(node);
}
async function loadOrders() {
  orders = await api('/api/student/deliveries');
  const foodSelect = $('bill-form').elements.delivery_id;
  foodSelect.innerHTML = '<option value="">Choose a reserved food delivery</option>' + orders.filter(o => o.kind === 'food' && o.state === 'booked')
    .map(o => `<option value="${o.id}">#${o.id} · ${esc(o.service_date)} · ${esc(o.meeting_spot)}</option>`).join('');
  $('order-list').innerHTML = orders.length ? orders.map(o => {
    const detail = o.kind === 'grocery'
      ? o.items.map(i => `<div>${esc(i.quantity)} ${esc(i.item_name)} <span class="meta">${i.claimed_shop_id ? 'Claimed by shop #' + i.claimed_shop_id : 'Awaiting claim'}</span></div>`).join('')
      : o.bills.map(b => `<div>Restaurant #${b.shop_id}, ref ${esc(b.order_ref)} · ${b.confirmed_at ? 'Ready confirmed' : 'Awaiting restaurant'} · <a href="/api/bills/${b.id}/image" target="_blank" rel="noopener">View bill</a></div>`).join('') || `<div class="meta">Slot reserved. Upload restaurant bills by ${esc(clockLabel(o.order_cutoff))} on its service date.</div>`;
    return `<article class="item-card"><h3>#${o.id} · ${o.kind === 'food' ? 'Food pickup' : 'Grocery basket'} <span class="badge">${esc(o.state)}</span></h3>
      <p>${esc(o.service_date)} · Meet at ${esc(o.meeting_spot)}</p>${detail}
      <p class="meta">${o.weight_is_final ? 'Final' : 'Estimated'} weight: ${(o.total_grams/1000).toFixed(2)} kg · Delivery fee: ₹${o.delivery_fee_rupees}${o.kind === 'grocery' ? ' · Claimed shop bills: ₹' + (o.shop_total_paise/100).toFixed(2) : ''}</p></article>`;
  }).join('') : '<p class="hint">No requests yet.</p>';
}
function claimCard(item) {
  const node = document.createElement('article'); node.className = 'item-card';
  node.innerHTML = `<h3>${esc(item.item_name)}</h3><p>${esc(item.quantity)} · Estimated ${(item.estimated_grams/1000).toFixed(2)} kg</p>
    <p class="meta">Delivery #${item.delivery_id}${item.preferred_shop_id ? ' · requested this shop' : ''}</p>
    <form class="claim-form"><label>Item price ₹<input name="price" type="number" min="0" max="100000" step="0.01" required></label>
    <label>Actual grams<input name="grams" type="number" min="1" max="100000" required value="${item.estimated_grams}"></label>
    <button class="primary">Claim and lock</button></form>`;
  node.querySelector('form').onsubmit = async event => {
    event.preventDefault(); const form = event.currentTarget; const button = form.querySelector('button'); button.disabled = true;
    try { await post(`/api/vendor/items/${item.id}/claim`, {price_rupees:Number(form.elements.price.value),actual_grams:Number(form.elements.grams.value)});
      toast('Claim locked to your shop. Other shops cannot see it.'); await loadVendor();
    } catch (e) { toast(e.message, true); await loadVendor(); } finally { button.disabled = false; }
  };
  return node;
}
function billCard(bill) {
  const node = document.createElement('article'); node.className = 'item-card';
  node.innerHTML = `<h3>Delivery #${bill.delivery_id} · ${esc(bill.order_ref)}</h3>
    <p>Estimated ${(bill.estimated_grams/1000).toFixed(2)} kg · <a href="/api/bills/${bill.id}/image" target="_blank" rel="noopener">View uploaded bill</a></p>
    ${bill.confirmed_at ? '<span class="badge">Ready confirmed</span>' : `<form class="claim-form"><label>Actual food grams<input name="grams" type="number" min="1" max="100000" value="${bill.estimated_grams}" required></label><button class="primary">Confirm ready for 7 PM</button></form>`}`;
  const form = node.querySelector('form'); if (form) form.onsubmit = async event => {
    event.preventDefault(); try { await post(`/api/vendor/bills/${bill.id}/confirm`, {actual_grams:Number(form.elements.grams.value)}); toast('Food readiness confirmed.'); await loadVendor(); }
    catch(e) { toast(e.message, true); }
  };
  return node;
}
async function loadVendor() {
  if (user?.role !== 'vendor') return;
  const data = await api('/api/vendor/queue');
  $('vendor-title').textContent = data.shop;
  $('vendor-subtitle').textContent = data.kind === 'grocery' ? `Unclaimed items appear ${clockLabel(data.claim_start)}–6 PM IST. A claim locks the item to your shop.` : 'Only bills addressed to your restaurant are visible. Confirm food ready before 7 PM.';
  $('vendor-open').replaceChildren(); $('vendor-mine').replaceChildren();
  if (data.kind === 'grocery') {
    $('vendor-open').append(...data.open.map(claimCard));
    if (!data.open.length) $('vendor-open').innerHTML = `<p class="hint">No available items now. Today's claim window is ${esc(clockLabel(data.claim_start))}–6 PM IST.</p>`;
    $('vendor-mine').innerHTML = data.mine.length ? data.mine.map(i => `<article class="item-card"><h3>${esc(i.item_name)} <span class="badge">${i.delivery_state === 'cancelled' ? 'Booking cancelled' : 'Locked to you'}</span></h3><p>${esc(i.quantity)} · ${(i.actual_grams/1000).toFixed(2)} kg · ₹${(i.price_paise/100).toFixed(2)}</p><p class="meta">Delivery #${i.delivery_id}</p></article>`).join('') : '<p class="hint">Nothing claimed yet.</p>';
  } else {
    $('vendor-open').append(...data.bills.filter(b => !b.confirmed_at).map(billCard));
    $('vendor-mine').append(...data.bills.filter(b => b.confirmed_at).map(billCard));
    if (!data.bills.some(b => !b.confirmed_at)) $('vendor-open').innerHTML = '<p class="hint">No pending bills for your restaurant.</p>';
    if (!data.bills.some(b => b.confirmed_at)) $('vendor-mine').innerHTML = '<p class="hint">No confirmed bills yet.</p>';
  }
}
async function loadManifest() {
  const day = $('ops-date').value || istDate();
  const data = await api(`/api/operator/manifest?day=${encodeURIComponent(day)}`);
  $('route-count').textContent = `${data.deliveries.length} / ${data.capacity} slots · ${data.date}`;
  const form = $('settings-form');
  form.elements.grocery_cutoff.value = data.settings.grocery_cutoff;
  form.elements.food_cutoff.value = data.settings.food_cutoff;
  form.elements.capacity.value = data.settings.capacity;
  const m = data.summary;
  $('ops-metrics').innerHTML = [
    [m.booked,'Booked'],[m.delivered,'Delivered'],[m.unclaimed_items,'Unclaimed items'],
    [m.unconfirmed_bills,'Unconfirmed food bills'],
    ['₹' + ((m.shop_paid_paise - m.student_collected_paise)/100).toFixed(2),'Shop paid less student collected']
  ].map(([value,label]) => `<div class="metric"><strong>${esc(value)}</strong><span>${esc(label)}</span></div>`).join('');
  $('manifest').innerHTML = data.deliveries.length ? data.deliveries.map(d => {
    const lines = d.kind === 'grocery'
      ? d.items.map(i => `<div><b>Item #${i.id}</b> · ${esc(i.quantity)} ${esc(i.item_name)} · ${esc(data.shops[i.claimed_shop_id] || 'Unclaimed')} · ${i.actual_grams || i.estimated_grams} g ${i.price_paise !== null ? '· ₹' + (i.price_paise/100).toFixed(2) : ''}</div>`).join('')
      : d.bills.map(b => `<div>${esc(data.shops[b.shop_id] || 'Shop')} · ref ${esc(b.order_ref)} · ${b.confirmed_at ? 'Ready' : 'Not confirmed'} · <a href="/api/bills/${b.id}/image" target="_blank" rel="noopener">Bill photo</a></div>`).join('') || '<div>No bills uploaded yet</div>';
    return `<article class="item-card"><h3>#${d.id} ${d.kind === 'food' ? 'FOOD GROUP' : 'GROCERY BAG'} · ${esc(d.student_name)} <span class="badge">${esc(d.state)}</span></h3>
      <p>${esc(d.student_phone)} · Meet at ${esc(d.meeting_spot)}</p>${lines}
      <p class="meta">${(d.total_grams/1000).toFixed(2)} kg · Delivery fee ₹${d.delivery_fee_rupees}${d.kind === 'grocery' ? ' · Claimed shop bills ₹' + (d.shop_total_paise/100).toFixed(2) : ''}</p>
      <p class="meta">Manual records: shops paid ₹${(d.shop_paid_paise/100).toFixed(2)} · student collected ₹${(d.student_collected_paise/100).toFixed(2)}</p>
      ${d.state === 'booked' ? `<div class="actions"><button class="secondary complete" data-id="${d.id}">Mark delivered</button><button class="danger cancel" data-id="${d.id}">Cancel booking</button></div>` : ''}
      <form class="money-form" data-id="${d.id}"><label>Record payment<select name="kind"><option value="student_collected">Collected from student</option>${d.kind === 'grocery' ? '<option value="shop_paid">Paid to shop</option>' : ''}</select></label><label>Amount ₹<input name="amount_rupees" type="number" step="0.01" min="0.01" required></label><label>Reference / note<input name="note" required minlength="3"></label><button class="secondary">Record</button></form>
      </article>`;
  }).join('') : '<p class="hint">No deliveries booked for this date.</p>';
  document.querySelectorAll('.complete').forEach(b => b.onclick = async () => {
    try { await post(`/api/operator/deliveries/${b.dataset.id}/complete`, {}); await loadManifest(); toast('Delivery marked complete.'); }
    catch(e) {toast(e.message,true);}
  });
  document.querySelectorAll('.cancel').forEach(b => b.onclick = async () => {
    const reason = prompt(`Why cancel delivery #${b.dataset.id}? This does not refund any shop payment.`);
    if (!reason) return;
    try { await post(`/api/operator/deliveries/${b.dataset.id}/cancel`, {reason}); await loadManifest(); await loadActivity(); toast('Booking cancelled and logged.'); }
    catch(e) {toast(e.message,true);}
  });
  document.querySelectorAll('.money-form').forEach(f => f.onsubmit = async e => {
    e.preventDefault();
    try { await post(`/api/operator/deliveries/${f.dataset.id}/money`, {
      kind:f.elements.kind.value, amount_rupees:Number(f.elements.amount_rupees.value), note:f.elements.note.value
    }); await loadManifest(); await loadActivity(); toast('Manual payment recorded.'); }
    catch(error) {toast(error.message,true);}
  });
}
async function loadActivity() {
  const rows = await api('/api/operator/activity');
  $('activity').innerHTML = rows.length ? rows.map(x => `<div class="activity-row"><b>${esc(x.action)}</b> · ${esc(x.target)}<br>${esc(x.detail)}<br><span class="meta">${esc(x.actor)} · ${esc(x.created_at)}</span></div>`).join('') : '<p class="hint">No activity yet.</p>';
}
async function enter() {
  try { user = await api('/api/me'); } catch { user = null; }
  clearInterval(vendorTimer); vendorTimer = null;
  if (vendorSocket) { vendorSocket.close(); vendorSocket = null; }
  if (!user) { show('auth'); $('identity').textContent = ''; return; }
  $('identity').textContent = user.name; show(user.role);
  if (user.role === 'student') {
    shops = await api('/api/shops'); $('bill-form').elements.shop_id.innerHTML = shopOptions('restaurant');
    $('grocery-lines').replaceChildren(); addGroceryLine(); await loadOrders(); selectTab('grocery');
  } else if (user.role === 'vendor') {
    await loadVendor();
    vendorSocket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws/vendor`);
    vendorSocket.onmessage = () => loadVendor().catch(()=>{});
    vendorTimer = setInterval(() => loadVendor().catch(()=>{}), 5000); // fallback if socket disconnects
  }
  else {
    shops = await api('/api/shops');
    $('override-form').elements.shop_id.innerHTML = '<option value="">Release to open queue</option>' +
      shops.filter(s => s.kind === 'grocery').map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
    $('ops-date').value = istDate(); await loadManifest(); await loadActivity();
  }
}

$('show-login').onclick = () => { $('login-form').classList.remove('hidden'); $('register-form').classList.add('hidden'); $('show-login').classList.add('selected'); $('show-register').classList.remove('selected'); };
$('show-register').onclick = () => { $('login-form').classList.add('hidden'); $('register-form').classList.remove('hidden'); $('show-register').classList.add('selected'); $('show-login').classList.remove('selected'); };
$('login-form').onsubmit = async event => { event.preventDefault(); try { await post('/api/login', formValues(event.currentTarget)); await enter(); } catch(e) {toast(e.message,true);} };
$('register-form').onsubmit = async event => { event.preventDefault(); try { await post('/api/register', formValues(event.currentTarget)); toast('Account created. Sign in now.'); $('show-login').click(); } catch(e) {toast(e.message,true);} };
$('logout').onclick = async () => { await post('/api/logout', {}); await enter(); };
document.querySelectorAll('.tabs button').forEach(b => b.onclick = () => selectTab(b.dataset.tab));
$('add-line').onclick = addGroceryLine;
$('grocery-form').onsubmit = async event => {
  event.preventDefault(); const form = event.currentTarget;
  const items = [...$('grocery-lines').children].map(row => ({
    item_name: row.querySelector('.item-name').value, quantity:row.querySelector('.item-quantity').value,
    estimated_grams:Number(row.querySelector('.item-grams').value),
    preferred_shop_id:Number(row.querySelector('.item-shop').value) || null
  }));
  try { const d = await post('/api/student/groceries', {meeting_spot:form.elements.meeting_spot.value,items});
    toast(`Grocery basket #${d.delivery_id} saved for ${d.service_date}.`); form.reset(); $('grocery-lines').replaceChildren(); addGroceryLine(); await loadOrders(); selectTab('orders');
  } catch(e) { toast(e.message,true); }
};
$('food-form').onsubmit = async event => {
  event.preventDefault(); try { const d = await post('/api/student/food', {meeting_spot:event.currentTarget.elements.meeting_spot.value});
    await loadOrders(); $('bill-form').elements.delivery_id.value = String(d.delivery_id); toast(d.message); }
  catch(e) {toast(e.message,true);}
};
$('bill-form').onsubmit = async event => {
  event.preventDefault(); const form = event.currentTarget, file = form.elements.file.files[0];
  if (!file || file.size > 2_000_000) { toast('Use an image under 2 MB.',true); return; }
  const reader = new FileReader(); reader.onload = async () => {
    try { await post(`/api/student/food/${form.elements.delivery_id.value}/bills`, {
      shop_id:Number(form.elements.shop_id.value), order_ref:form.elements.order_ref.value,
      estimated_grams:Number(form.elements.estimated_grams.value), image_data:reader.result
    }); toast('Bill added. Upload another restaurant bill to the same delivery ID if needed.');
      form.elements.order_ref.value=''; form.elements.file.value=''; await loadOrders();
    } catch(e) {toast(e.message,true);}
  }; reader.readAsDataURL(file);
};
$('refresh-vendor').onclick = () => loadVendor().catch(e => toast(e.message,true));
$('refresh-manifest').onclick = () => loadManifest().catch(e => toast(e.message,true));
$('refresh-activity').onclick = () => loadActivity().catch(e => toast(e.message,true));
$('settings-form').onsubmit = async event => {
  event.preventDefault(); const f = event.currentTarget, day = $('ops-date').value;
  try { await put(`/api/operator/settings/${day}`, {
    grocery_cutoff:f.elements.grocery_cutoff.value, food_cutoff:f.elements.food_cutoff.value,
    capacity:Number(f.elements.capacity.value)
  }); await loadManifest(); await loadActivity(); await loadSchedule();
    toast(`Cutoffs and slot limit saved for ${day}. Existing bookings keep their service date.`);
  } catch(e) {toast(e.message,true);}
};
$('override-form').onsubmit = async event => {
  event.preventDefault(); const f = event.currentTarget;
  const shop = Number(f.elements.shop_id.value) || null;
  try { await post(`/api/operator/items/${f.elements.item_id.value}/override`, {
    shop_id:shop, price_rupees:shop ? Number(f.elements.price_rupees.value) : null,
    actual_grams:shop ? Number(f.elements.actual_grams.value) : null, reason:f.elements.reason.value
  }); f.reset(); await loadManifest(); await loadActivity(); toast('Claim correction saved and logged.'); }
  catch(e) {toast(e.message,true);}
};
$('shop-form').onsubmit = async event => { event.preventDefault(); try { await post('/api/operator/shops', formValues(event.currentTarget));
  toast('Shop login created.'); event.currentTarget.reset(); shops = await api('/api/shops');
  $('override-form').elements.shop_id.innerHTML = '<option value="">Release to open queue</option>' + shops.filter(s => s.kind === 'grocery').map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
  } catch(e) {toast(e.message,true);} };
document.addEventListener('visibilitychange', () => { if (!document.hidden && user?.role === 'vendor') loadVendor().catch(()=>{}); });
formatTime(); setInterval(formatTime, 30000); loadSchedule().catch(()=>{});
setInterval(() => loadSchedule().catch(()=>{}), 60000);
enter().catch(e => toast(e.message,true));
