
export const $ = id => document.getElementById(id);
export const select = (selector, root=document) => Array.from(root.querySelectorAll(selector));
export const elem = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = text;
    if (cls) node.className = cls;
    return node;
};
const fmtMoney = new Intl.NumberFormat('vi-VN');
export const money = n => n == null ? '—' : fmtMoney.format(n) + ' đ';
const tz = { timeZone: 'Asia/Ho_Chi_Minh' };
export const stamp = at => at ? new Date(at).toLocaleString('vi-VN', {...tz, dateStyle:'short', timeStyle:'short'}) : '—';
export const clock = at => at ? new Date(at).toLocaleTimeString('vi-VN', tz) : '—';
export const set = (id,value) => { $(id).textContent = value ?? '—'; };
export const daily = at => new Date(at + 'T12:00:00+07:00').toLocaleDateString('vi-VN', {...tz, day:'2-digit', month:'2-digit'});

export async function request(path, data, redirect=true) {
    const options = data === undefined ? {} : {method:'POST', headers:{
        'Content-Type':'application/json', 'X-Parking-Action':'1'
    }, body:JSON.stringify(data)};
    const response = await fetch(path, options);
    const body = await response.json();
    if (!response.ok) {
        if (response.status === 401 && redirect) location.replace('/');
        throw new Error(body.error || 'Yêu cầu thất bại.');
    }
    return body;
}

export const action = (name, data={}) => request('/api/actions/' + name, data);
let timer;
export function toast(text) {
    const el = $('toast');
    el.textContent = text;
    el.style.display = 'block';
    clearTimeout(timer);
    timer = setTimeout(() => { el.style.display = 'none'; }, 4200);
}

export function eventButton(label, handler, classes='btn secondary') {
    const button = elem('button', label, classes);
    button.type = 'button';
    button.addEventListener('click', handler);
    return button;
}

export function dialog(title, fields, submit) {
    const modal = $('modal');
    if (modal.open) modal.close();
    set('modalTitle', title);
    set('modalError', '');
    const inputs = $('modalFields');
    inputs.replaceChildren();
    const controls = {};
    for (const field of fields) {
        if (field.node) {
            inputs.append(field.node);
            continue;
        }
        const label = elem('label', field.label, 'modal-field');
        const input = elem(field.options ? 'select' : 'input');
        controls[field.name] = input;
        if (field.options) {
            for (const [value, title] of field.options) {
                const option = elem('option', title);
                option.value = value;
                input.add(option);
            }
        } else {
            input.type = field.type || 'text';
        }
        if (field.value != null) input.value = field.value;
        for (const name of ['min','max','maxLength','readOnly','required','autocomplete']) {
            if (field[name] !== undefined) input[name] = field[name];
        }
        label.append(input);
        inputs.append(label);
    }
    const button = $('modalForm').querySelector('button[type=submit]');
    button.disabled = false;
    button.hidden = !submit;
    $('cancel').onclick = () => modal.close();
    $('modalForm').onsubmit = async event => {
        event.preventDefault();
        if (button.disabled || !submit) return;
        const values = Object.fromEntries(Object.entries(controls).map(([name,input]) =>
            [name, input.type === 'checkbox' ? input.checked
                : input.type === 'number' ? input.valueAsNumber : input.value]));
        button.disabled = true;
        set('modalError', '');
        try {
            const after = await submit(values);
            modal.close();
            if (typeof after === 'function') after();
        } catch (error) {
            set('modalError', error.message);
        } finally {
            button.disabled = false;
        }
    };
    modal.showModal();
    return controls;
}

export function table(body, rows, columns) {
    body.replaceChildren();
    if (!rows.length) {
        const tr = elem('tr');
        const td = elem('td', 'Không có dữ liệu phù hợp.', 'muted');
        td.colSpan = columns;
        tr.append(td);
        body.append(tr);
    }
    for (const row of rows) {
        const tr = elem('tr');
        for (const value of row) {
            const td = elem('td');
            if (value instanceof Node) td.append(value);
            else td.textContent = value ?? '—';
            tr.append(td);
        }
        body.append(tr);
    }
}

export function slots(container, values, admin=false) {
    container.replaceChildren(...values.map((plate, i) => {
        const node = elem('div', null, 'slot' + (plate ? (admin ? ' busy' : ' occupied') : ''));
        const title = 'P' + (i + 1);
        node.append(elem('div', plate ? '🚘' : '🅿'), elem('strong', title),
                    elem('span', plate || 'Trống'));
        node.setAttribute('aria-label', title + ' · ' + (plate || 'Trống'));
        return node;
    }));
}

export function track(render) {
    let current = null;
    let pending = null;
    let socket;
    const refresh = () => {
        if (pending) {
            return pending.then(() => refresh());
        }
        pending = request('/api/state').then(data => {
            if (!current || current.revision !== data.revision || current.today.date !== data.today.date) {
                current = data;
                render(current);
            }
            return current;
        }).finally(() => { pending = null; });
        return pending;
    };
    const background = () => refresh().catch(error => toast(error.message));
    function connect() {
        socket = new WebSocket((location.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + location.host + '/ws');
        socket.onmessage = event => {
            if (JSON.parse(event.data).revision !== current?.revision) background();
        };
        socket.onclose = () => setTimeout(connect, 2500);
    }
    background();
    connect();
    setInterval(background, 10000);
    $('logout').addEventListener('click', async () => {
        try {
            await request('/api/logout', {});
            location.replace('/');
        } catch (error) {
            toast(error.message);
        }
    });
    return {
        get value() { return current; },
        async run(name, data={}) {
            const result = await action(name, data);
            await refresh();
            if (result.message) toast(result.message);
            if (result.denied) throw new Error(result.message);
            return result;
        }
    };
}

