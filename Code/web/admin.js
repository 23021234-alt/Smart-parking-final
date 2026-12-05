
import { $, select, elem, set, stamp, clock, daily, money, slots, table, dialog, eventButton, toast, track } from './common.js';

const titles = {
    dashboard:'Tổng quan hệ thống', activecars:'Xe đang gửi', history:'Lịch sử xe vào / ra',
    revenue:'Quản lý doanh thu', statistics:'Báo cáo thống kê', rfid:'Quản lý thẻ RFID',
    staff:'Quản lý nhân viên', devices:'Giám sát thiết bị', alerts:'Cảnh báo hệ thống',
    settings:'Cấu hình hệ thống'
};

function navigate(page) {
    const target = Object.hasOwn(titles, page) ? page : 'dashboard';
    select('.nav').forEach(button => {
        const active = button.dataset.page === target;
        button.classList.toggle('active', active);
        if (active) button.setAttribute('aria-current', 'page');
        else button.removeAttribute('aria-current');
    });
    select('.view').forEach(el => el.classList.toggle('active', el.id === target));
    set('pagetitle', titles[target]);
    set('crumb', titles[target].toUpperCase());
    window.scrollTo({top:0});
}

const tab = () => navigate(location.hash.slice(1));
window.addEventListener('hashchange', tab);
select('.nav').forEach(button => button.onclick = () => { location.hash = button.dataset.page; });
$('showHistory').onclick = () => { location.hash = 'history'; };
tab();

const tag = (name, style='') => elem('span', name, 'tag ' + style);
const grouped = (...items) => {
    const box = elem('div', null, 'actions-inline');
    box.append(...items);
    return box;
};
const total = (rows, key) => rows.reduce((val, row) => val + row[key], 0);

function metrics(section, values, hints=[]) {
    select('#' + section + ' .metric').forEach((el,i) => { el.textContent = values[i]; });
    select('#' + section + ' .hint').forEach((el,i) => { el.textContent = hints[i] ?? ''; });
}

function drawBars(container, series) {
    const scale = Math.max(1, ...series.flatMap(row => [row.entered,row.exited]));
    const graph = elem('div', null, 'dashboard-bars');
    for (const row of series) {
        const col = elem('div');
        const duo = elem('span', null, 'bar-pair');
        duo.title = daily(row.date) + ' · Vào ' + row.entered + ' · Ra ' + row.exited;
        for (const n of [row.entered,row.exited]) {
            const bar = elem('i');
            bar.style.height = (85 * n / scale) + '%';
            duo.append(bar);
        }
        col.append(duo, elem('small', daily(row.date)));
        graph.append(col);
    }
    container.replaceChildren(graph);
}

function drawLine(container, series) {
    const canvas = elem('canvas');
    canvas.width = 730;
    canvas.height = 260;
    const context = canvas.getContext('2d');
    context.font = '18px sans-serif';
    context.lineWidth = 1;
    context.textAlign = 'center';
    const scale = Math.max(1000, Math.ceil(Math.max(...series.map(row => row.revenue)) / 4000) * 4000);
    for (let i=0; i<5; i++) {
        const y = 18 + i * 46;
        context.strokeStyle = '#2c3d56';
        context.beginPath();
        context.moveTo(74,y);
        context.lineTo(713,y);
        context.stroke();
        context.fillStyle = '#bed0e5';
        context.fillText((scale * (1-i/4)/1000).toLocaleString('vi-VN'), 36, y+5);
    }
    const points = series.map((row,i) => [95+i*99,202-row.revenue/scale*184]);
    context.strokeStyle = '#4f9cff';
    context.lineWidth = 4;
    context.beginPath();
    points.forEach(([x,y], i) => i ? context.lineTo(x,y) : context.moveTo(x,y));
    context.stroke();
    points.forEach(([x,y],i) => {
        context.fillStyle = '#4f9cff';
        context.beginPath();
        context.arc(x,y,5,0,2*Math.PI);
        context.fill();
        context.fillStyle = '#bed0e5';
        context.fillText(daily(series[i].date),x,236);
    });
    canvas.setAttribute('aria-label', series.map(row => daily(row.date) + ' ' + money(row.revenue)).join(', '));
    canvas.setAttribute('role','img');
    container.replaceChildren(canvas);
}

function activity(row, status) {
    const card = elem('div', null, 'activityitem');
    const detail = elem('div');
    detail.append(elem('b', row.text),elem('p', clock(row.at) + ' · ' + row.actor));
    card.append(elem('div', row.kind === 'warn' ? '⚠' : 'ⓘ', 'activityicon'),detail);
    if (status) card.append(status);
    return card;
}

function historyRows() {
    if (!app.value) return [];
    const search = $('historySearch').value.toUpperCase().trim();
    const compact = search.replace(/[^A-Z0-9]/g,'');
    const status = $('historyStatus').value;
    return app.value.history.filter(row => {
        const matchesFields = [row.plate,row.uid].some(value => value.includes(search)
            || (compact && value.replace(/[^A-Z0-9]/g,'').includes(compact)));
        return matchesFields && (status === 'all' || status === (row.exited ? 'Đã ra' : 'Đang gửi'));
    });
}

function historyTable() {
    table($('historyBody'), historyRows().map(c => [c.plate,c.uid,stamp(c.entered),stamp(c.exited),
        money(c.fee),tag(c.exited ? 'Đã ra' : 'Đang gửi',c.exited ? '' : 'warn')]),6);
}

function exportHistory() {
    function field(value) {
        let text = String(value ?? '');
        if (/^[=+\-@\t\r]/.test(text)) text = "'" + text;
        return '"' + text.replaceAll('"','""') + '"';
    }
    const rows = [['Biển số','RFID','Giờ vào','Giờ ra','Phí (VND)','Trạng thái'],
        ...historyRows().map(c => [c.plate,c.uid,stamp(c.entered),c.exited ? stamp(c.exited) : '',
            c.fee,c.exited ? 'Đã ra' : 'Đang gửi'])];
    const url = URL.createObjectURL(new Blob(['\ufeff' + rows.map(row => row.map(field).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
    const link = elem('a');
    link.href = url;
    link.download = 'smart_parking_history.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url),1000);
}

$('historySearch').oninput = historyTable;
$('historyStatus').onchange = historyTable;
$('exportHistory').onclick = exportHistory;

function cardForm(uid='', card={}) {
    const fields = [
        {name:'uid',label:'UID (ví dụ 04:A3:B2:11)', value:uid, required:true, readOnly:!!uid, maxLength:40},
        {name:'plate',label:'Biển số liên kết', value:card.plate, required:true, maxLength:16},
        {name:'type', label:'Loại thẻ',options:[['guest','Khách thường'],['monthly','Khách tháng']],value:card.type || 'guest'},
        {name:'expires',label:'Ngày hết hạn',type:'date',value:card.expires}
    ];
    const controls = dialog(uid ? 'Cập nhật thẻ RFID' : 'Đăng ký thẻ RFID', fields,
        values => app.run(uid ? 'edit-card' : 'add-card',values));
    function updateExpiry() {
        controls.expires.parentElement.hidden = controls.type.value !== 'monthly';
        controls.expires.required = controls.type.value === 'monthly';
    }
    controls.type.onchange = updateExpiry;
    updateExpiry();
}

function userForm(username='') {
    dialog(username ? 'Đặt lại mật khẩu cho ' + username : 'Thêm nhân viên', [
        {name:'username',label:'Tài khoản',value:username,readOnly:!!username,required:true,maxLength:32},
        {name:'password',label:'Mật khẩu (ít nhất 10 ký tự)',type:'password',autocomplete:'new-password',required:true,maxLength:128}
    ], values => app.run(username ? 'reset-user' : 'add-user',values));
}

$('addCard').onclick = () => cardForm();
$('addUser').onclick = () => userForm();
const activeBody = document.querySelector('#activecars tbody');
const staffBody = document.querySelector('#staff tbody');
const audit = document.querySelector('#staff > .panel:last-child');
const alerts = document.querySelector('#alerts .activity');
const devices = document.querySelector('#devices .devices');
const recent = document.querySelector('#dashboard .activity');
const fees = {first:'feeFirst',next:'feeNext',cap:'feeMax'};
const dirty = new Set();
for (const id of [...Object.values(fees),'mode','confidence']) $(id).oninput = () => dirty.add(id);

async function settingsSave(name, data, ids) {
    try {
        for (const value of Object.values(data)) {
            if (typeof value === 'number' && !Number.isInteger(value)) throw new Error('Hãy nhập số nguyên cho các trường cấu hình.');
        }
        await app.run(name,data);
        ids.forEach(id => dirty.delete(id));
        settingsInputs(app.value);
    } catch (error) { toast(error.message); }
}
$('saveFees').onclick = () => settingsSave('fees',
    Object.fromEntries(Object.entries(fees).map(([k,id]) => [k,$(id).valueAsNumber])),Object.values(fees));
$('saveSettings').onclick = () => settingsSave('settings',
    {mode:$('mode').value,confidence:$('confidence').valueAsNumber},['mode','confidence']);

function settingsInputs(s) {
    for (const [k,id] of [...Object.entries(fees),['mode','mode'],['confidence','confidence']]) {
        if (!dirty.has(id)) $(id).value = s.settings[k];
    }
}

function render(s) {
    const occupied = s.active.length;
    const capacity = (occupied/6).toLocaleString('vi-VN',{style:'percent',maximumFractionDigits:1});
    const yesterday = s.series.at(-2);
    const versus = n => (n > 0 ? '+' : '') + n + ' so với hôm qua';
    metrics('dashboard',[s.today.entered,s.today.exited,money(s.today.revenue),occupied + ' / 6'],
        [versus(s.today.entered-yesterday.entered),versus(s.today.exited-yesterday.exited),'Đã xác nhận', 'Công suất ' + capacity]);
    const ledger = s.ledger.filter(p => p.fee > 0);
    const paid = ledger.filter(p => p.status === 'paid');
    const collected = total(paid,'fee');
    const due = total(ledger,'fee');
    metrics('revenue',[money(due),money(collected),money(due-collected),paid.length]);
    const split = document.querySelector('#revenue .layout > .panel:nth-child(2)');
    const cash = total(paid.filter(p => p.method === 'cash'),'fee');
    const transfer = collected - cash;
    const ratio = value => collected ? (100*value/collected) + '%' : '0%';
    select('.panelhead b',split).forEach((el,i) => el.textContent = money([cash,transfer][i]));
    select('.progress span',split).forEach((el,i) => el.style.width = ratio([cash,transfer][i]));
    const hours = Array(24).fill(0);
    const weekStart = s.series[0].date;
    for (const car of s.history) {
        for (const at of [car.entered,car.exited]) {
            if (at && at.slice(0,10) >= weekStart) hours[Number(at.slice(11,13))]++;
        }
    }
    const max = Math.max(...hours);
    const peak = max ? String(hours.indexOf(max)).padStart(2,'0') + ':00' : '—';
    metrics('statistics',[total(s.series,'entered'),total(s.series,'exited'),peak,capacity]);
    for (const id of ['trafficChart','trafficChart2']) drawBars($(id),s.series);
    for (const id of ['revenueChart','revenueChart2','revenueChart3']) drawLine($(id),s.series);
    slots($('slots'),s.slots,true);
    recent.replaceChildren(...s.logs.slice(0,5).map(item => activity(item)));
    document.querySelector('#activecars .tag').textContent = occupied + ' phiên hoạt động';
    table(activeBody,s.active.map(c => {
        const n = Math.max(0,Math.floor((Date.now()-new Date(c.entered))/60000));
        return [c.plate,c.uid,stamp(c.entered),Math.floor(n/60) + ' giờ ' + n%60 + ' phút',tag('Đang gửi')];
    }),5);
    historyTable();
    table($('rfidBody'),Object.entries(s.cards).map(([uid,c]) => [
        uid,c.plate,c.type === 'monthly' ? 'Khách tháng · ' + c.expires : 'Khách thường',
        tag(c.active ? 'Hoạt động' : 'Đã khóa',c.active ? '' : 'bad'),
        grouped(eventButton('Sửa',() => cardForm(uid,c)),
            eventButton(c.active ? 'Khóa thẻ' : 'Mở khóa', () =>
                dialog((c.active ? 'Khóa thẻ ' : 'Mở khóa thẻ ') + uid,[],() => app.run('toggle-card',{uid,active:!c.active}))))
    ]),5);
    table(staffBody,s.users.map(u => [u.username,u.role === 'admin' ? 'Quản trị viên' : 'Nhân viên',
        tag(u.active ? 'Hoạt động' : 'Tạm khóa',u.active ? '' : 'warn'),
        u.role === 'admin' ? 'Toàn quyền' : 'Camera, barrier, xử lý lỗi',
        u.role === 'admin' ? '—' : grouped(eventButton('Đổi mật khẩu',() => userForm(u.username)),
            eventButton(u.active ? 'Khóa' : 'Mở khóa', () =>
                dialog('Đổi trạng thái ' + u.username,[],() => app.run('toggle-user',{username:u.username,active:!u.active}))))
    ]),5);
    audit.replaceChildren(elem('h3','Nhật ký thao tác'),...s.logs.slice(0,30).map(item => activity(item)));
    const warnings = s.logs.filter(item => item.kind === 'warn');
    document.querySelector('#alerts .panelhead .tag').textContent = warnings.filter(item => !item.ack).length + ' cần xem';
    alerts.replaceChildren(...warnings.map(item => activity(item,item.ack
        ? tag('Đã xem · ' + item.ack.by)
        : eventButton('Đánh dấu đã xem', async () => {
            try { await app.run('ack',{id:item.id}); } catch (error) { toast(error.message); }
        }))));
    if (!warnings.length) alerts.append(elem('p','Chưa có cảnh báo.'));
    for (const node of select('.device',devices)) {
        const status = node.querySelector('.tag');
        status.textContent = s.demo ? 'Mô phỏng' : 'Chưa kết nối';
        status.className = 'tag warn';
    }
    const barrier = devices.lastElementChild.querySelector('.tag');
    const info = lane => s.gates[lane] ? 'mở' : 'đóng';
    barrier.textContent = s.demo ? 'IN ' + info('IN') + ' · OUT ' + info('OUT') + ' (mô phỏng)' : 'Chưa kết nối';
    settingsInputs(s);
}
const app = track(render);

