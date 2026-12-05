
import { $, request, set } from './common.js';
$('login').addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.target.querySelector('button');
    button.disabled = true;
    set('error', '');
    try {
        const data = Object.fromEntries(new FormData(event.target));
        const response = await request('/api/login', data, false);
        location.replace(response.redirect);
    } catch (error) {
        set('error', error.message);
    } finally {
        button.disabled = false;
    }
});

