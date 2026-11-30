(() => {
  const page = document.getElementById('tplPage');
  const modal = document.getElementById('uploadTplModal');
  const form = document.getElementById('tplUploadForm');
  const review = document.getElementById('tplReviewModal');
  const reviewBody = document.getElementById('tplReviewBody');
  if (!page || !modal || !form) return;
  const canEdit = page.dataset.canEdit === '1'; // may upload templates and logos and change a template's logo
  const HEX = /^[0-9A-F]{6}$/;
  const SHA = /^[0-9a-f]{64}$/;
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
  const logoImage = (sha, alt) => {
    const img = document.createElement('img');
    img.className = 'tpl-logo-img';
    img.alt = alt || 'Logo';
    if (SHA.test(sha || '')) img.src = `/aria/api/logos/${sha}.png`;
    return img;
  };
  const mm = (twips) => (twips / 1440 * 25.4).toFixed(0) + ' mm';
  const fail = (error) => showToast((error && error.detail) || 'Something went wrong. Try again.', 'error');
  const reload = () => setTimeout(() => location.reload(), 700);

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
      showToast('Template ready. Review any extracted images and choose a logo in Design and logo.');
      reload();
    } catch (error) { fail(error); }
  });

  // ── Organization logo library ──────────────────────────────────────────────────────────────────────────────
  const logoForm = document.getElementById('tplLogoForm');
  logoForm?.addEventListener('submit', async event => {
    event.preventDefault();
    const file = document.getElementById('tplLogoFile').files[0];
    if (!file) { showToast('Select a logo file', 'error'); return; }
    const body = new FormData();
    body.append('file', file);
    body.append('name', document.getElementById('tplLogoName').value.trim());
    try {
      await ApiClient.withButtonState(logoForm.querySelector('button[type="submit"]'), {pendingLabel: 'Uploading...',
        fn: () => ApiClient.request('/aria/api/logos', {method: 'POST', body, actionId: 'aria.logo_upload'})});
      showToast('Logo added to your organization\'s logos.');
      reload();
    } catch (error) { fail(error); }
  });

  document.querySelectorAll('.js-remove-logo').forEach(button => {
    button.addEventListener('click', async () => {
      const id = Number(button.dataset.logoId);
      if (!Number.isSafeInteger(id) || id < 1) return;
      if (!confirm(`Remove the logo "${button.dataset.logoName}"? Templates that use it will have no logo.`)) return;
      try {
        await ApiClient.withButtonState(button, {pendingLabel: 'Removing...', fn: () => ApiClient.request(
          `/aria/api/logos/${id}`, {method: 'DELETE', actionId: 'aria.logo_remove'})});
        showToast('Logo removed');
        reload();
      } catch (error) { fail(error); }
    });
  });

  // ── A template's design and logo ───────────────────────────────────────────────────────────────────────────
  function section(title, ...children) {
    const wrap = el('section');
    wrap.append(el('h4', title), ...children);
    return wrap;
  }

  function renderDesign(design, logos) {
    reviewBody.replaceChildren();
    const profile = design.profile;
    if (!profile) {
      reviewBody.append(el('p', 'This template was uploaded before designs were read. Its design is read ' +
        'automatically the first time a document is built with it, or now. None of its text is used.'));
      if (!canEdit) return;
      const read = el('button', 'Read design', 'btn btn-primary');
      read.type = 'button';
      read.addEventListener('click', async () => {
        try {
          await ApiClient.withButtonState(read, {pendingLabel: 'Reading...', fn: () => ApiClient.request(
            `/aria/api/templates/${design.id}/extract`, {method: 'POST', timeoutMs: 120000, actionId: 'aria.template_extract'})});
          await openDesign(design.id);
        } catch (error) { fail(error); }
      });
      reviewBody.append(read);
      return;
    }
    const pageSpec = profile.page;
    const facts = el('div', null, 'tpl-facts');
    facts.append(el('span', `Page ${mm(pageSpec.width_twips)} x ${mm(pageSpec.height_twips)}`),
      el('span', `Margins ${mm(pageSpec.margins_twips.top)} top, ${mm(pageSpec.margins_twips.left)} left`),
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

    reviewBody.append(logoSection(design, logos));

    const actions = el('div', null, 'tpl-actions');
    if (canEdit) {
      const make = el('button', design.has_preview ? 'Make a new preview' : 'Make preview', 'btn btn-secondary');
      make.type = 'button';
      make.addEventListener('click', async () => {
        try {
          await ApiClient.withButtonState(make, {pendingLabel: 'Making preview...', fn: () => ApiClient.request(
            `/aria/api/templates/${design.id}/preview`, {method: 'POST', timeoutMs: 180000, actionId: 'aria.template_preview'})});
          await openDesign(design.id);
        } catch (error) { fail(error); }
      });
      actions.append(make);
    }
    if (design.has_preview) {
      const link = el('a', 'Download preview (PDF)', 'btn btn-secondary');
      link.href = `/aria/api/templates/${design.id}/preview.pdf`;
      actions.append(link);
    }
    if (actions.childElementCount) {
      reviewBody.append(section('Preview (optional)', el('p', 'The preview lays out sample content (a PCI DSS ' +
        'policy for another organization) with this design, so you can check the look.', 'tpl-muted'), actions));
    }
  }

  function logoSection(design, logos) {
    const wrap = el('div', null, 'tpl-logo-wrap');
    const chosen = design.logo;
    const where = chosen ? [chosen.header ? 'header' : '', chosen.cover ? 'cover' : ''].filter(Boolean).join(' and ') : '';
    wrap.append(el('p', chosen ? `Chosen: shown in the ${where}.` : 'No logo selected. Images from the sample template are never applied until you choose one.'));
    if (chosen) wrap.append(logoImage(chosen.sha256, 'Chosen logo'));
    if (!canEdit) return section('Logo', wrap);
    if (design.shared) {
      wrap.append(el('p', 'This template is shared with every organization, so it cannot carry your logo. Upload a ' +
        'copy of it for your organization instead.', 'tpl-muted'));
      return section('Logo', wrap);
    }

    const list = el('div', null, 'tpl-logos');
    const name = 'tplLogoChoice';
    const option = (value, labelText, sha) => {
      const label = el('label', null, 'tpl-logo-option');
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = name;
      radio.value = value;
      radio.checked = chosen ? chosen.sha256 === value : value === '';
      label.append(radio);
      if (sha) label.append(logoImage(sha, labelText));
      label.append(el('span', labelText));
      list.append(label);
    };
    logos.forEach(logo => option(logo.sha256, logo.name, logo.sha256));
    option('', 'No logo', null);
    if (!logos.length) {
      wrap.append(el('p', 'Your organization has no logos yet. Add one on this page, under Your organization\'s logos.',
        'tpl-muted'));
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

    const save = el('button', 'Save logo', 'btn btn-primary');
    save.type = 'button';
    save.addEventListener('click', async () => {
      const picked = list.querySelector(`input[name="${name}"]:checked`);
      if (!picked) { showToast('Choose a logo or No logo', 'error'); return; }
      try {
        await ApiClient.withButtonState(save, {pendingLabel: 'Saving...', fn: () => ApiClient.request(
          `/aria/api/templates/${design.id}/logo`, {method: 'POST', actionId: 'aria.template_logo',
            body: {sha256: picked.value || null, header: inHeader.checked, cover: onCover.checked}})});
        showToast('Logo saved');
        await openDesign(design.id);
      } catch (error) { fail(error); }
    });
    const actions = el('div', null, 'tpl-actions');
    actions.append(save);
    wrap.append(list, headerLabel, coverLabel, actions);
    return section('Logo', wrap);
  }

  async function openDesign(id) {
    try {
      const [design, logos] = await Promise.all([
        ApiClient.request(`/aria/api/templates/${id}/design`, {actionId: 'aria.template_design'}),
        ApiClient.request('/aria/api/logos', {actionId: 'aria.logo_list'}),
      ]);
      document.getElementById('tplReviewTitle').textContent = 'Template: ' + (design.name || '');
      renderDesign(design, Array.isArray(logos) ? logos : []);
      review.classList.add('open');
    } catch (error) { fail(error); }
  }

  document.querySelectorAll('.js-review-template').forEach(button => {
    button.addEventListener('click', () => {
      const id = Number(button.dataset.templateId);
      if (Number.isSafeInteger(id) && id > 0) openDesign(id);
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
