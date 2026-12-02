/* Findings assigned to the signed-in person (audit workflow plan, A5). DOM only: text goes in with textContent. */
(function () {
  'use strict';
  const panel = document.getElementById('gaFindingsPanel');
  const list = document.getElementById('gaFindings');
  if (!panel || !list) return;
  const EDITABLE = ['Open', 'RCA'];
  const FIELDS = [
    ['root_cause', 'Why it happened (root cause)'],
    ['corrective_action', 'What you will do (corrective action)'],
    ['preventive_action', 'How it will not happen again (optional)'],
  ];
  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }
  function say(text) {
    const status = document.getElementById('gaStatus');
    if (status) status.textContent = text;
  }
  async function send(id, body, done) {
    say('Saving…');
    try {
      await ApiClient.request('/grid/api/my-findings/' + id, {method: 'PUT', body, actionId: 'grid.my-finding.' + id});
    } catch (error) {
      say((error && (error.detail || error.message)) || 'That did not work. Reload the page and try again.');
      return;
    }
    await load();
    say(done);
  }
  function card(f) {
    const box = el('div', null, 'ga-item');
    box.append(el('strong', f.title));
    const where = [f.audit_name, f.ctrl_ref ? f.ctrl_ref + ' ' + (f.control_name || '') : '', f.severity,
      'stage: ' + (f.cap_status || 'Open'), f.due_date ? 'due ' + f.due_date : ''].filter(Boolean).join(' · ');
    box.append(el('small', where, 'ga-muted'));
    if (f.description) box.append(el('p', f.description, 'ga-note'));
    if (f.mgmt_response_status === 'Rejected' && f.mgmt_response) {
      box.append(el('p', 'Returned by management: ' + f.mgmt_response, 'ga-note'));
    }
    const stage = f.cap_status || 'Open';
    const locked = !!f.is_locked;
    if (EDITABLE.includes(stage) && !locked) {
      const form = el('form', null, 'ga-form');
      FIELDS.forEach(([name, label]) => {
        const wrap = el('label', label, 'ga-wide');
        const area = document.createElement('textarea');
        area.name = name; area.rows = 3; area.maxLength = 4000; area.value = f[name] || '';
        wrap.append(area);
        form.append(wrap);
      });
      const actions = el('div', null, 'ga-actions ga-wide');
      const save = el('button', 'Save', 'btn btn-secondary'); save.type = 'button';
      const submit = el('button', 'Submit the plan', 'btn btn-primary'); submit.type = 'submit';
      actions.append(save, submit);
      form.append(actions);
      const values = () => Object.fromEntries(FIELDS.map(([name]) => [name, form.elements[name].value]));
      save.addEventListener('click', () => send(f.id, {...values(), action: 'save'}, 'Saved.'));
      form.addEventListener('submit', event => {
        event.preventDefault();
        send(f.id, {...values(), action: 'submit'}, 'Plan submitted for the management decision.');
      });
      box.append(form);
    } else {
      FIELDS.forEach(([name, label]) => { if (f[name]) box.append(el('p', label + ': ' + f[name], 'ga-note')); });
      if (['Approved', 'Implementation'].includes(stage) && !locked) {
        const done = el('button', 'The work is done', 'btn btn-primary'); done.type = 'button';
        done.addEventListener('click', () => send(f.id, {action: 'implemented'}, 'Sent to the audit team to verify.'));
        const actions = el('div', null, 'ga-actions'); actions.append(done);
        box.append(actions);
      } else {
        box.append(el('small', locked ? 'The audit is locked.' : 'Nothing for you to do at this stage.', 'ga-muted'));
      }
    }
    return box;
  }
  async function load() {
    let rows;
    try { rows = await ApiClient.request('/grid/api/my-findings'); } catch (error) { panel.hidden = true; return; }
    list.replaceChildren(...(rows || []).map(card));
    panel.hidden = !(rows || []).length;
  }
  load();
})();
