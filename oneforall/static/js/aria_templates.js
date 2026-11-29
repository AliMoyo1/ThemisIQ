(() => {
  const page = document.getElementById('tplPage');
  const modal = document.getElementById('uploadTplModal');
  const form = document.getElementById('tplUploadForm');
  const review = document.getElementById('tplReviewModal');
  const reviewBody = document.getElementById('tplReviewBody');
  if (!page || !modal || !form) return;
  const userId = Number(page.dataset.userId);
  const canApprove = page.dataset.canApprove === '1';
  const canEdit = page.dataset.canEdit === '1'; // may make previews and choose the logo
  const HEX = /^[0-9A-F]{6}$/;
  const ROLE_LABELS = {body: 'Body text', title: 'Title', subtitle: 'Subtitle', heading_1: 'Heading 1',
    heading_2: 'Heading 2', heading_3: 'Heading 3', caption: 'Caption'};

  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  };
  const swatch = (hex) => {
    const node = el('span', null, 'tpl-swatch');
    if (HEX.test(hex || '')) node.style.backgroundColor = '#' + hex; // CSSOM, allowed under the style policy
    node.setAttribute('aria-hidden', 'true');
    return node;
  };
  const colour = (hex) => {
    const wrap = el('span');
    if (!HEX.test(hex || '')) { wrap.textContent = 'Default'; return wrap; }
    wrap.append(swatch(hex), document.createTextNode('#' + hex));
    return wrap;
  };
  const mm = (twips) => (twips / 1440 * 25.4).toFixed(0) + ' mm';
  const fail = (error) => showToast((error && error.detail) || 'Something went wrong. Try again.', 'error');

  document.querySelector('[data-open-template-modal]')?.addEventListener('click', () => modal.classList.add('open'));
  document.querySelector('[data-close-template-modal]')?.addEventListener('click', () => modal.classList.remove('open'));
  modal.addEventListener('click', event => { if (event.target === modal) modal.classList.remove('open'); });
  document.querySelector('[data-close-review-modal]')?.addEventListener('click', () => review.classList.remove('open'));
  review?.addEventListener('click', event => { if (event.target === review) review.classList.remove('open'); });

  form.addEventListener('submit', async event => {
    event.preventDefault();
    const file = document.getElementById('tpl-file').files[0];
    if (!file) { showToast('Select a file', 'error'); return; }
    const body = new FormData();
    body.append('file', file);
    body.append('name', document.getElementById('tpl-name').value.trim());
    body.append('description', document.getElementById('tpl-desc').value.trim());
    body.append('doc_type', document.getElementById('tpl-doc-type').value);
    body.append('is_default', document.getElementById('tpl-default').value);
    const button = form.querySelector('button[type="submit"]');
    try {
      await ApiClient.withButtonState(button, {pendingLabel: 'Reading design...', fn: () => ApiClient.request(
        '/aria/api/templates', {method: 'POST', body, timeoutMs: 120000, actionId: 'aria.template_upload'})});
      showToast('Template uploaded. Its design now needs review.');
      setTimeout(() => location.reload(), 900);
    } catch (error) { fail(error); }
  });

  function section(title, ...children) {
    const wrap = el('section');
    wrap.append(el('h4', title), ...children);
    return wrap;
  }

  function renderDesign(design) {
    reviewBody.replaceChildren();
    const states = {approved: 'Approved', needs_review: 'Waiting for review', rejected: 'Rejected', legacy: 'Not read yet'};
    reviewBody.append(el('p', 'Status: ' + (states[design.design_state] || design.design_state)));
    if (design.reviewed_at) {
      reviewBody.append(el('p', `Reviewed by ${design.reviewed_by_name || 'a reviewer'} on ${String(design.reviewed_at).slice(0, 10)}` +
        (design.review_note ? `: ${design.review_note}` : ''), 'tpl-muted'));
    }
    const profile = design.profile;
    if (!profile) {
      reviewBody.append(el('p', 'This template was uploaded before designs were reviewed. Read its design to review it; ' +
        'none of its text will be used.'));
      const read = el('button', 'Read design', 'btn btn-primary');
      read.type = 'button';
      read.addEventListener('click', async () => {
        try {
          await ApiClient.withButtonState(read, {pendingLabel: 'Reading...', fn: () => ApiClient.request(
            `/aria/api/templates/${design.id}/extract`, {method: 'POST', timeoutMs: 120000, actionId: 'aria.template_extract'})});
          await openReview(design.id);
        } catch (error) { fail(error); }
      });
      reviewBody.append(read);
      return;
    }
    const page = profile.page;
    const facts = el('div', null, 'tpl-facts');
    facts.append(el('span', `Page ${mm(page.width_twips)} x ${mm(page.height_twips)}`),
      el('span', `Margins ${mm(page.margins_twips.top)} top, ${mm(page.margins_twips.left)} left`),
      el('span', profile.header && profile.header.show_title ? 'Header shows the title' : 'No header text'),
      el('span', profile.footer && profile.footer.page_numbers ? 'Footer shows page numbers' : 'No page numbers'));
    reviewBody.append(section('Page', facts));

    const table = el('table', null, 'tpl-roles');
    const head = el('tr');
    ['Style', 'Font', 'Size', 'Colour', 'Weight'].forEach(h => head.append(el('th', h)));
    table.append(head);
    Object.keys(ROLE_LABELS).forEach(role => {
      const spec = (profile.roles || {})[role];
      if (!spec) return;
      const row = el('tr');
      const cell = el('td');
      cell.append(colour(spec.color));
      row.append(el('td', ROLE_LABELS[role]), el('td', spec.font || 'Default'),
        el('td', spec.size_half_points ? (spec.size_half_points / 2) + ' pt' : 'Default'), cell,
        el('td', [spec.bold ? 'Bold' : '', spec.italic ? 'Italic' : ''].filter(Boolean).join(', ') || 'Regular'));
      table.append(row);
    });
    reviewBody.append(section('Text styles', table));

    const tableFacts = el('div', null, 'tpl-facts');
    const t = profile.table || {};
    const border = el('span', 'Borders ');
    border.append(colour(t.border_color));
    const fill = el('span', 'Header row ');
    fill.append(colour(t.header_fill));
    tableFacts.append(border, fill);
    reviewBody.append(section('Tables', tableFacts));

    if (design.issues && design.issues.length) {
      const list = el('ul', null, 'tpl-notes');
      design.issues.forEach(issue => list.append(el('li', issue.message || issue.code)));
      reviewBody.append(section('Not carried over', list));
    }

    reviewBody.append(logoSection(design));

    if (design.design_state !== 'needs_review') return;
    const actions = el('div', null, 'tpl-actions');
    const make = el('button', design.preview_sha256 ? 'Make a new preview' : 'Make preview', 'btn btn-secondary');
    make.type = 'button';
    make.addEventListener('click', async () => {
      try {
        await ApiClient.withButtonState(make, {pendingLabel: 'Making preview...', fn: () => ApiClient.request(
          `/aria/api/templates/${design.id}/preview`, {method: 'POST', timeoutMs: 180000, actionId: 'aria.template_preview'})});
        await openReview(design.id);
      } catch (error) { fail(error); }
    });
    if (canEdit) actions.append(make);
    if (design.preview_sha256) {
      const link = el('a', 'Download preview (PDF)', 'btn btn-secondary');
      link.href = `/aria/api/templates/${design.id}/preview.pdf`;
      actions.append(link);
    }
    reviewBody.append(section('Preview', el('p', 'The preview lays out sample content (a PCI DSS policy for another ' +
      'organization) with this design, so you can check the look with text that is plainly not the sample\'s.',
      'tpl-muted'), actions));

    if (!canApprove) return;
    if (Number(design.created_by) === userId) {
      reviewBody.append(el('p', 'You uploaded this template, so someone else must approve its design.', 'tpl-muted'));
      return;
    }
    if (!design.logo_decided) {
      reviewBody.append(el('p', 'Choose the logo above (or record that documents carry no logo) before deciding.',
        'tpl-muted'));
      return;
    }
    if (!design.preview_sha256) {
      reviewBody.append(el('p', 'Make a preview and open it before deciding.', 'tpl-muted'));
      return;
    }
    const decision = el('div', null, 'tpl-review');
    const label = el('label', 'Note (needed to reject)');
    const note = el('textarea');
    note.rows = 2;
    note.maxLength = 1000;
    label.htmlFor = note.id = 'tplReviewNote';
    const buttons = el('div', null, 'tpl-actions');
    const decide = (kind, button) => async () => {
      try {
        await ApiClient.withButtonState(button, {pendingLabel: 'Saving...', fn: () => ApiClient.request(
          `/aria/api/templates/${design.id}/review`, {method: 'POST', actionId: 'aria.template_review',
            body: {decision: kind, preview_sha256: design.preview_sha256, note: note.value.trim()}})});
        showToast(kind === 'approve' ? 'Design approved' : 'Design rejected');
        setTimeout(() => location.reload(), 700);
      } catch (error) { fail(error); }
    };
    const approve = el('button', 'Approve design', 'btn btn-primary');
    const reject = el('button', 'Reject design', 'btn btn-secondary');
    approve.type = reject.type = 'button';
    approve.addEventListener('click', decide('approve', approve));
    reject.addEventListener('click', decide('reject', reject));
    buttons.append(approve, reject);
    decision.append(label, note, buttons);
    reviewBody.append(section('Decision', el('p', 'Approve only after opening the preview above. Your decision is ' +
      'recorded against that exact preview.', 'tpl-muted'), decision));
  }

  const PLACEMENTS = {header: 'From the header', cover: 'From the cover', uploaded: 'Uploaded'};
  const SHA = /^[0-9a-f]{64}$/;

  function logoImage(design, sha) {
    const img = document.createElement('img');
    img.className = 'tpl-logo-img';
    img.alt = 'Logo candidate';
    if (SHA.test(sha)) img.src = `/aria/api/templates/${design.id}/logos/${sha}.png`;
    return img;
  }

  function logoSection(design) {
    const wrap = el('div', null, 'tpl-logo-wrap');
    const chosen = design.logo;
    const where = chosen ? [chosen.header ? 'header' : '', chosen.cover ? 'cover' : ''].filter(Boolean).join(' and ') : '';
    wrap.append(el('p', chosen ? `Chosen: shown in the ${where}.` :
      (design.logo_decided ? 'Recorded: documents carry no logo.' : 'No logo chosen yet.')));
    if (chosen) wrap.append(logoImage(design, chosen.sha256));
    if (design.design_state !== 'needs_review' || !canEdit) return section('Logo', wrap);

    const candidates = design.logo_candidates || [];
    const list = el('div', null, 'tpl-logos');
    const name = 'tplLogoChoice';
    const option = (value, labelText, sha) => {
      const label = el('label', null, 'tpl-logo-option');
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = name;
      radio.value = value;
      radio.checked = chosen ? chosen.sha256 === value : (design.logo_decided && value === '');
      label.append(radio);
      if (sha) label.append(logoImage(design, sha));
      label.append(el('span', labelText));
      list.append(label);
    };
    candidates.forEach(c => option(c.sha256, PLACEMENTS[c.placement] || 'Logo', c.sha256));
    option('', 'No logo', null);
    if (!candidates.length) {
      wrap.append(el('p', 'No usable logo was found in the template. Upload one below, or choose No logo.', 'tpl-muted'));
    }

    const box = (labelText, checked) => {
      const label = el('label', null, 'tpl-check');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = checked;
      label.append(input, document.createTextNode(' ' + labelText));
      return [label, input];
    };
    const [headerLabel, inHeader] = box('In the header of every page', chosen ? chosen.header : true);
    const [coverLabel, onCover] = box('On the cover', chosen ? chosen.cover : true);
    const [confirmLabel, confirmed] = box('Our organization may use this logo in its documents', Boolean(chosen));

    const save = el('button', 'Save logo choice', 'btn btn-primary');
    save.type = 'button';
    save.addEventListener('click', async () => {
      const picked = list.querySelector(`input[name="${name}"]:checked`);
      if (!picked) { showToast('Choose a logo or No logo', 'error'); return; }
      try {
        await ApiClient.withButtonState(save, {pendingLabel: 'Saving...', fn: () => ApiClient.request(
          `/aria/api/templates/${design.id}/logo`, {method: 'POST', actionId: 'aria.template_logo',
            body: {sha256: picked.value || null, header: inHeader.checked, cover: onCover.checked,
              confirmed: confirmed.checked}})});
        showToast('Logo choice saved. Make the preview again.');
        await openReview(design.id);
      } catch (error) { fail(error); }
    });

    const upload = document.createElement('input');
    upload.type = 'file';
    upload.accept = '.png,.jpg,.jpeg,.gif';
    upload.id = 'tplLogoUpload';
    const uploadLabel = el('label', 'Upload a logo (PNG, JPEG or GIF, up to 2 MB)');
    uploadLabel.htmlFor = upload.id;
    const send = el('button', 'Upload logo', 'btn btn-secondary');
    send.type = 'button';
    send.addEventListener('click', async () => {
      const file = upload.files[0];
      if (!file) { showToast('Select a logo file', 'error'); return; }
      const body = new FormData();
      body.append('file', file);
      try {
        await ApiClient.withButtonState(send, {pendingLabel: 'Uploading...', fn: () => ApiClient.request(
          `/aria/api/templates/${design.id}/logo-upload`, {method: 'POST', body, actionId: 'aria.template_logo_upload'})});
        showToast('Logo added. Choose it and save.');
        await openReview(design.id);
      } catch (error) { fail(error); }
    });
    const actions = el('div', null, 'tpl-actions');
    actions.append(save);
    const uploadRow = el('div', null, 'tpl-actions');
    uploadRow.append(upload, send);
    wrap.append(list, headerLabel, coverLabel, confirmLabel, actions, uploadLabel, uploadRow);
    return section('Logo', wrap);
  }

  async function openReview(id) {
    try {
      const design = await ApiClient.request(`/aria/api/templates/${id}/design`, {actionId: 'aria.template_design'});
      document.getElementById('tplReviewTitle').textContent = 'Template design: ' + (design.name || '');
      renderDesign(design);
      review.classList.add('open');
    } catch (error) { fail(error); }
  }

  document.querySelectorAll('.js-review-template').forEach(button => {
    button.addEventListener('click', () => {
      const id = Number(button.dataset.templateId);
      if (Number.isSafeInteger(id) && id > 0) openReview(id);
    });
  });

  document.querySelectorAll('.js-delete-template').forEach(button => {
    button.addEventListener('click', async () => {
      const id = Number(button.dataset.templateId);
      if (!Number.isSafeInteger(id) || id < 1) return;
      if (!confirm('Delete template "' + button.dataset.templateName + '"? This cannot be undone.')) return;
      const response = await fetch('/aria/api/templates/' + id, {method: 'DELETE'});
      const data = await response.json();
      if (data.ok) {
        showToast('Template deleted');
        setTimeout(() => location.reload(), 800);
      } else {
        showToast(data.error || 'Failed', 'error');
      }
    });
  });
})();
