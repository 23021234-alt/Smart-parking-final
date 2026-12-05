
import { $, request, set } from './common.js';
$('pay')?.addEventListener('click', async () => {
    const button = $('pay');
    button.disabled = true;
    try {
        await request(location.pathname + '/confirm', {}, false);
        set('payStatus', 'Đã xác nhận');
        button.hidden = true;
    } catch (error) {
        set('payStatus', error.message);
        button.disabled = false;
    }
});

