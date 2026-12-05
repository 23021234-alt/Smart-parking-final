
import { $, select, elem, set, slots, clock, money, toast, eventButton, dialog, track } from './common.js';

const labels = {IN:'In', OUT:'Out'};
const guarded = fn => async () => {
    if (!app.value) return;
    try { await fn(); } catch (error) { toast(error.message); }
};

function render(s) {
    const auto = s.settings.mode === 'AUTO';
    set('mode', '● ' + s.settings.mode);
    set('toggleAuto', auto ? '⏸ TẠM DỪNG AUTO' : '▶ BẬT AUTO');
    set('operator', s.user.username);
    $('adminLink').hidden = s.user.role !== 'admin';
    set('occupiedCount', s.active.length);
    set('freeCount', 6 - s.active.length);
    set('inCount', s.today.entered);
    set('outCount', s.today.exited);
    slots($('slots'), s.slots);
    set('simulate', '▶ Mô phỏng lượt xe');
    $('simulate').disabled = !s.demo;
    $('checkout').disabled = !s.demo;
    for (const lane of ['IN','OUT']) {
        const suffix = labels[lane];
        const info = s.lanes[lane];
        for (const name of ['plate','ocr','rfid']) {
            set(name + suffix, info?.[name === 'rfid' ? 'uid' : 'plate']);
        }
        const status = $('status' + suffix);
        status.textContent = s.gates[lane] ? 'ĐANG MỞ · MÔ PHỎNG' : 'ĐANG ĐÓNG · MÔ PHỎNG';
        status.classList.toggle('green', s.gates[lane]);
    }
    set('confidenceIn', s.lanes.IN?.confidence == null ? '—' : s.lanes.IN.confidence + '%');
    set('verifyIn', s.lanes.IN?.result);
    $('verifyIn').classList.toggle('green', ['Hợp lệ','Đã đối chiếu'].includes(s.lanes.IN?.result));
    set('fee', money(s.lanes.OUT?.fee));
    set('paymentOut', s.lanes.OUT?.result);
    if (displayedLogs !== s.staff_logs[0]?.id || !$('log').childElementCount) {
        displayedLogs = s.staff_logs[0]?.id;
        $('log').replaceChildren(...s.staff_logs.map(item => {
            const node = elem('div', null, 'logitem');
            node.append(elem('span', clock(item.at), 'time'),
                        elem('span', item.text, item.kind === 'warn' ? 'amber' : item.kind === 'ok' ? 'green' : ''));
            return node;
        }));
    }
}

function simulate() {
    dialog('Mô phỏng lượt xe', [{
        name:'lane', label:'Làn xe', options:[['IN','IN · Xe vào'],['OUT','OUT · Xe ra']]
    }], values => values.lane === 'IN' ? showEntry : showExit);
}

function showEntry() {
    const fields = [
        {name:'plate', label:'Biển số đọc được', required:true, maxLength:16},
        {name:'uid', label:'UID RFID đã quét', required:true, maxLength:40},
        {name:'confidence', label:'Độ tin cậy OCR mô phỏng (%)', type:'number', min:0, max:100, value:97, required:true},
        {name:'reviewed', label:'Đã đối chiếu biển số thủ công', type:'checkbox'}
    ];
    const controls = dialog('Ghi nhận lượt vào', fields, values => app.run('entry',values));
    controls.plate.placeholder = 'VD 29B-456.78';
    controls.uid.placeholder = 'VD 04:72:AB:10';
}

function showExit() {
    const options = app.value.active.map(car => [car.id, car.plate + ' · P' + car.slot]);
    if (!options.length) { toast('Bãi hiện không có xe.'); return; }
    dialog('Kiểm tra xe ở làn ra', [
        {name:'car', label:'Phiên gửi xe', options},
        {name:'plate', label:'Biển số quan sát được', required:true, maxLength:16},
        {name:'uid', label:'UID RFID đã quét', required:true, maxLength:40}
    ], async data => {
        const result = await app.run('quote',data);
        return () => paymentDetail(result.payment);
    });
}

function paymentDetail(token) {
    const payment = app.value.payments.find(item => item.token === token);
    if (!payment) { toast('Giao dịch đã được xử lý.'); return; }
    const node = elem('div', null, 'qr-controls');
    node.append(elem('p', payment.plate + ' · ' + money(payment.fee)));
    if (payment.status === 'paid') {
        node.append(elem('p', 'Đã xác nhận phí. Xác nhận khi xe đã đi qua cổng ra mô phỏng.'));
        dialog('Xác nhận lượt ra', [{node}], () => app.run('exit', {token}));
        return;
    }
    if (!payment.covered) {
        const path = '/pay/' + token;
        const link = elem('a', 'Mở màn hình thanh toán QR');
        link.href = path;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        const qr = elem('img');
        qr.src = path + '/qr.png';
        qr.alt = 'QR thanh toán mô phỏng';
        qr.onerror = () => { qr.hidden = true; };
        node.append(link, qr);
    }
    node.append(eventButton('Hủy giao dịch đang chờ', async () => {
        if (!confirm('Hủy giao dịch đang chờ cho ' + payment.plate + '?')) return;
        try { await app.run('cancel-payment', {token}); $('modal').close(); }
        catch (error) { set('modalError', error.message); }
    }));
    const options = payment.covered
        ? [['monthly','Miễn phí theo thẻ tháng']]
        : [['cash','Đã nhận tiền mặt'],['check','Kiểm tra thanh toán QR']];
    dialog('Thanh toán lượt ra', [{node},{name:'method', label:'Xác nhận', options}],
        async ({method}) => {
            if (method !== 'check') await app.run('settle', {token,method});
            if (app.value.payments.find(item => item.token === token)?.status !== 'paid') {
                throw new Error('Mã QR chưa được xác nhận. Hãy hoàn tất ở màn hình thanh toán.');
            }
            return () => paymentDetail(token);
        });
}

function checkout() {
    if (!app.value.payments.length) { showExit(); return; }
    const container = elem('div', null, 'actions-inline');
    for (const payment of app.value.payments) {
        const status = payment.status === 'paid' ? 'Đã xác nhận' : 'Chờ thanh toán';
        container.append(eventButton(payment.plate + ' · ' + status, () => paymentDetail(payment.token)));
    }
    container.append(eventButton('Kiểm tra xe khác', showExit));
    dialog('Giao dịch cổng ra', [{node:container}]);
}

let displayedLogs;
const app = track(render);
const updateClock = () => set('clock', clock(new Date()));
updateClock();
setInterval(updateClock, 1000);
$('toggleAuto').onclick = guarded(() => app.run('mode'));
$('simulate').onclick = guarded(simulate);
$('checkout').onclick = guarded(checkout);
$('clearLog').onclick = guarded(() => {
    dialog('Xóa hiển thị nhật ký Staff?', [], () => app.run('clear-log'));
});
for (const button of select('[data-gate]')) {
    button.onclick = guarded(() => {
        const {gate,command} = button.dataset;
        dialog((command === 'open' ? 'Mở ngay' : 'Xác nhận đóng') + ' barrier ' + gate + ' · Mô phỏng',
            [{name:'reason', label:'Lý do thao tác', required:true, maxLength:160}],
            values => app.run('gate', {lane:gate, command, ...values}));
    });
}

