/* ════════════════════════════════════════
   UPLOAD PAGE
   ════════════════════════════════════════ */
if (document.getElementById('uploadForm')) {
  const form       = document.getElementById('uploadForm');
  const dropZone   = document.getElementById('dropZone');
  const fileInput  = document.getElementById('fileInput');
  const previewGrid = document.getElementById('previewGrid');
  const dropPrompt = document.getElementById('dropPrompt');
  const fileCountRow = document.getElementById('fileCountRow');
  const fileCountLabel = document.getElementById('fileCountLabel');
  const clearBtn   = document.getElementById('clearBtn');
  const submitBtn  = document.getElementById('submitBtn');
  const overlay    = document.getElementById('processingOverlay');
  const gdriveInput = document.getElementById('gdriveUrl');

  let files = [];

  const PROCESSING_STEPS = [
    'Downloading files…',
    'Enhancing photos…',
    'Analyzing item…',
    'Writing your listing…',
  ];

  // ── Drop zone interactions ──

  dropZone.addEventListener('click', e => {
    if (!e.target.closest('.remove-file-btn')) fileInput.click();
  });

  dropZone.addEventListener('dragover', e => {
    e.preventDefault();
    dropZone.classList.add('drag-over');
  });
  ['dragleave', 'dragend'].forEach(ev =>
    dropZone.addEventListener(ev, () => dropZone.classList.remove('drag-over'))
  );
  dropZone.addEventListener('drop', e => {
    e.preventDefault();
    dropZone.classList.remove('drag-over');
    addFiles([...e.dataTransfer.files]);
  });

  fileInput.addEventListener('change', () => {
    addFiles([...fileInput.files]);
    fileInput.value = '';
  });

  clearBtn.addEventListener('click', e => {
    e.stopPropagation();
    files = [];
    render();
  });

  // ── Drive URL shows analyze hint ──
  gdriveInput?.addEventListener('input', () => {
    updateAnalyzeVisibility();
  });

  function updateAnalyzeVisibility() {
    const hasFiles = files.length > 0;
    const hasUrl = gdriveInput && gdriveInput.value.trim().length > 0;
    // (no analyze button in new design — just drives submit readiness)
  }

  function addFiles(incoming) {
    const imageTypes = new Set(['image/jpeg','image/png','image/webp','image/bmp','image/tiff','image/heic']);
    const valid = incoming.filter(f =>
      imageTypes.has(f.type) || f.type === 'application/pdf' ||
      f.name.match(/\.(jpe?g|png|webp|bmp|tiff?|heic?|pdf)$/i)
    );
    const remaining = Math.max(0, 20 - files.length);
    files = [...files, ...valid.slice(0, remaining)];
    render();
  }

  function removeFile(idx) {
    files.splice(idx, 1);
    render();
  }

  function render() {
    if (files.length === 0) {
      previewGrid.classList.add('hidden');
      dropPrompt.classList.remove('hidden');
      fileCountRow.classList.add('hidden');
      syncInput();
      return;
    }

    dropPrompt.classList.add('hidden');
    previewGrid.classList.remove('hidden');
    fileCountRow.classList.remove('hidden');

    const nPdf = files.filter(f => f.name.toLowerCase().endsWith('.pdf')).length;
    const nImg = files.length - nPdf;
    const parts = [];
    if (nImg) parts.push(`${nImg} photo${nImg !== 1 ? 's' : ''}`);
    if (nPdf) parts.push(`${nPdf} PDF${nPdf !== 1 ? 's' : ''}`);
    fileCountLabel.textContent = parts.join(', ') + ' selected';

    previewGrid.innerHTML = '';
    files.forEach((file, i) => {
      const div = document.createElement('div');
      div.className = 'preview-item';

      const isPdf = file.name.toLowerCase().endsWith('.pdf');
      if (isPdf) {
        div.innerHTML = `<div class="pdf-tile">
          <i class="bi bi-file-earmark-pdf-fill"></i>
          <span>${file.name}</span>
        </div>`;
      } else {
        const img = document.createElement('img');
        const url = URL.createObjectURL(file);
        img.src = url;
        img.onload = () => URL.revokeObjectURL(url);
        div.appendChild(img);
      }

      const rm = document.createElement('button');
      rm.type = 'button';
      rm.className = 'remove-file-btn';
      rm.textContent = '×';
      rm.addEventListener('click', e => { e.stopPropagation(); removeFile(i); });
      div.appendChild(rm);

      previewGrid.appendChild(div);
    });

    syncInput();
  }

  function syncInput() {
    const dt = new DataTransfer();
    files.forEach(f => dt.items.add(f));
    fileInput.files = dt.files;
  }

  // ── Submit → fetch + SSE progress ──

  const labelEl = document.getElementById('processingLabel');
  const fillEl  = document.getElementById('processingFill');

  function setProgress(detail, progress) {
    if (labelEl) labelEl.textContent = detail || 'Processing…';
    if (fillEl)  fillEl.style.width = Math.max(2, progress) + '%';
  }

  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    overlay.classList.remove('hidden');
    submitBtn.disabled = true;
    setProgress('Starting…', 2);

    try {
      const fd = new FormData(form);
      const res = await fetch('/process', { method: 'POST', body: fd });
      const body = await res.json();

      if (body.error === 'no_files') {
        overlay.classList.add('hidden');
        submitBtn.disabled = false;
        window.location.href = '/?error=no_files';
        return;
      }
      if (body.error === 'limit') {
        window.location.href = '/?error=limit';
        return;
      }
      if (body.error) throw new Error(body.error);

      const { job_id } = body;
      let es, drops = 0;

      // The job carries on if the stream drops, and a new stream picks up where
      // it is. Give up only when it cannot be reached for about 30 seconds.
      const connect = () => {
        es = new EventSource(`/progress/${job_id}`);

        es.onmessage = (evt) => {
          drops = 0;
          const data = JSON.parse(evt.data);

          if (data.step === 'error') {
            es.close();
            overlay.classList.add('hidden');
            submitBtn.disabled = false;
            alert('Error: ' + (data.error || 'Something went wrong.'));
            return;
          }

          setProgress(data.detail, data.progress);

          if (data.step === 'done') {
            es.close();
            setProgress('Done!', 100);
            setTimeout(() => {
              window.location.href = `/result/${data.result_id}`;
            }, 300);
          }
        };

        es.onerror = () => {
          es.close();
          if (++drops <= 10) { setTimeout(connect, 3000); return; }
          overlay.classList.add('hidden');
          submitBtn.disabled = false;
          alert('Lost connection to server. Please try again.');
        };
      };
      connect();

    } catch (err) {
      overlay.classList.add('hidden');
      submitBtn.disabled = false;
      alert('Error: ' + err.message);
    }
  });
}


/* ════════════════════════════════════════
   WORKSPACE / RESULT PAGE
   ════════════════════════════════════════ */
if (typeof RAW_LISTING !== 'undefined') {
  const editor = document.getElementById('listingEditor');
  const hero   = document.getElementById('galleryHero');

  // ── Render listing into contenteditable ──
  let currentMarkdown = RAW_LISTING;

  function setListing(markdown) {
    currentMarkdown = markdown;
    if (editor && typeof marked !== 'undefined') {
      editor.innerHTML = marked.parse(markdown);
    }
  }

  setListing(RAW_LISTING);
  if (editor && SAVED_HTML) editor.innerHTML = SAVED_HTML;   // edited by hand earlier

  // ── Save hand edits as they are typed ──
  // The editor's text as markdown, so the headline stays a headline.
  function editorMarkdown() {
    const inline = node => [...node.childNodes].map(n => {
      if (n.nodeType === Node.TEXT_NODE) return n.textContent.replace(/\s+/g, ' ');
      if (n.nodeName === 'BR') return '\n';
      const text = inline(n);
      if (!text.trim()) return text;
      if (/^(STRONG|B)$/.test(n.nodeName)) return `**${text}**`;
      if (/^(EM|I)$/.test(n.nodeName)) return `*${text}*`;
      return text;
    }).join('');
    const isBlock = n => /^(H[1-6]|P|DIV|UL|OL|LI|BLOCKQUOTE|HR|TABLE|PRE|SECTION|ARTICLE)$/.test(n.nodeName);
    const blocks = [];
    const walk = parent => {
      let loose = [];
      const flush = () => {
        const text = inline({ childNodes: loose }).trim();
        if (text) blocks.push(text);
        loose = [];
      };
      parent.childNodes.forEach(n => {
        if (!isBlock(n)) { loose.push(n); return; }
        flush();
        if (/^H[1-6]$/.test(n.nodeName)) {
          const text = inline(n).trim();
          if (text) blocks.push('#'.repeat(+n.nodeName[1]) + ' ' + text);
        } else if (/^[UO]L$/.test(n.nodeName)) {
          blocks.push([...n.children].map((li, i) =>
            (n.nodeName === 'OL' ? `${i + 1}. ` : '- ') + inline(li).trim()).join('\n'));
        } else walk(n);
      });
      flush();
    };
    if (editor) walk(editor);
    return blocks.join('\n\n');
  }

  const saveState = document.getElementById('saveState');
  let unsaved = false, saveTimer = null, saving = Promise.resolve();

  function saveNow(leaving = false) {
    clearTimeout(saveTimer);
    if (!unsaved) return saving;
    unsaved = false;
    currentMarkdown = editorMarkdown();
    const request = fetch(`/draft/${RESULT_ID}`, {
      method: 'PUT',
      keepalive: leaving,   // finishes after the page has gone; limited to 64 KB
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ at: Date.now(), listing_text: currentMarkdown, listing_html: editor.innerHTML }),
    });
    saving = request.then(res => {
      if (!res.ok) throw new Error(res.status);
      if (!unsaved) saveState.textContent = 'Saved';
    }).catch(() => {
      unsaved = true;
      saveState.textContent = 'Not saved';
    });
    return saving;
  }

  editor?.addEventListener('input', () => {
    unsaved = true;
    saveState.textContent = 'Saving…';
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => saveNow(), 600);
  });
  window.addEventListener('pagehide', () => saveNow(true));
  window.addEventListener('beforeunload', e => {
    // Only when saving has failed; otherwise pagehide saves it.
    if (unsaved && saveState.textContent === 'Not saved') e.preventDefault();
  });

  // The server keeps an unpublished ad only while it is awake. Keep it awake for
  // up to 3 hours after the last thing done here, and say so if the ad is gone.
  let lastActive = Date.now();
  ['input', 'click', 'keydown'].forEach(t =>
    document.addEventListener(t, () => { lastActive = Date.now(); }, true));
  const aliveTimer = setInterval(checkAlive, 10 * 60 * 1000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { lastActive = Date.now(); checkAlive(); }
  });
  async function checkAlive() {
    if (Date.now() - lastActive > 3 * 60 * 60 * 1000) return;
    try {
      const res = await fetch(`/alive/${RESULT_ID}`);
      if (!res.ok || (await res.json()).ok) return;
    } catch { return; }   // offline or signed out: says nothing about the ad
    if (document.getElementById('expiredBar')) return;
    clearInterval(aliveTimer);
    const bar = document.createElement('div');
    bar.id = 'expiredBar';
    bar.className = 'drive-error-bar';
    bar.innerHTML = '<i class="bi bi-exclamation-circle"></i><span>This ad has expired on the server, '
      + 'so it can no longer be published or downloaded. Copy the text now if you want to keep it.</span>';
    document.querySelector('.shell').before(bar);
  }

  // ── Gallery navigation ──
  let currentIdx = 0;

  window.showPhoto = function(btn, idx) {
    currentIdx = idx;
    if (hero) {
      hero.style.opacity = '0';
      hero.onload = () => { hero.style.opacity = '1'; hero.onload = null; };
      hero.src = `/image/${RESULT_ID}/${idx}`;
    }
    document.querySelectorAll('.thumb-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    const dl = document.getElementById('downloadBtn');
    if (dl) dl.href = `/download/${RESULT_ID}/${idx}`;
  };

  // ── Enhancement presets ──
  document.querySelectorAll('.preset-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const preset = btn.dataset.preset;
      document.querySelectorAll('.preset-btn').forEach(b => {
        b.classList.remove('active');
        b.disabled = true;
      });
      btn.classList.add('active');

      try {
        await fetch(`/enhance/${RESULT_ID}/${preset}`, { method: 'POST' });
        // Reload all images with cache-buster
        const v = Date.now();
        if (hero) hero.src = `/image/${RESULT_ID}/${currentIdx}?v=${v}`;
        document.querySelectorAll('.thumb-btn img').forEach((img, i) => {
          img.src = `/image/${RESULT_ID}/${i}?v=${v}`;
        });
      } catch (e) {
        console.error('Enhance failed', e);
      } finally {
        document.querySelectorAll('.preset-btn').forEach(b => b.disabled = false);
      }
    });
  });

  // ── Regenerate ──
  document.getElementById('regenerateBtn')?.addEventListener('click', async () => {
    if (!confirm('Replace the current text with a new AI-generated version?')) return;

    const btn = document.getElementById('regenerateBtn');
    btn.disabled = true;
    btn.innerHTML = '<i class="bi bi-arrow-clockwise spin"></i> Regenerating…';
    if (editor) editor.style.opacity = '0.35';
    await saveNow();   // so a late save cannot land on top of the new text

    try {
      const res = await fetch(`/regenerate/${RESULT_ID}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ extra_info: refineInput?.value.trim() || '' }),
      });
      const data = await res.json();
      if (data.error) throw new Error(data.error);
      setListing(data.listing_text);
      saveState.textContent = '';
    } catch (e) {
      alert('Regeneration failed: ' + e.message);
    } finally {
      btn.disabled = false;
      btn.innerHTML = '<i class="bi bi-arrow-clockwise"></i> Regenerate';
      if (editor) editor.style.opacity = '1';
    }
  });

  // ── Copy ──
  document.getElementById('copyBtn')?.addEventListener('click', async () => {
    const btn = document.getElementById('copyBtn');
    try {
      await navigator.clipboard.writeText(editor?.innerText || '');
      btn.innerHTML = '<i class="bi bi-check2"></i> Copied!';
      setTimeout(() => { btn.innerHTML = '<i class="bi bi-clipboard"></i> Copy'; }, 2200);
    } catch {
      btn.textContent = 'Copy failed';
    }
  });

  // ── Refine with corrections ──
  const refineInput = document.getElementById('refineInput');
  const refineBtn   = document.getElementById('refineBtn');
  const REFINE_KEY  = 'adbuddy_refine_notes';

  // Restore saved notes
  if (refineInput) {
    refineInput.value = localStorage.getItem(REFINE_KEY) || '';
    refineInput.addEventListener('input', () => {
      localStorage.setItem(REFINE_KEY, refineInput.value);
    });
  }

  async function applyRefinement() {
    const correction = refineInput?.value.trim();
    if (!correction) return;

    refineBtn.disabled = true;
    refineBtn.innerHTML = '<i class="bi bi-hourglass-split"></i> Applying…';
    if (editor) editor.style.opacity = '0.35';
    await saveNow();   // the correction applies to the text as edited

    try {
      const res = await fetch(`/refine/${RESULT_ID}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          correction,
          current_text: currentMarkdown,
        }),
      });
      const data = await res.json();
      if (data.error) throw new Error(data.error);
      setListing(data.listing_text);
      saveState.textContent = '';
    } catch (e) {
      alert('Could not apply correction: ' + e.message);
    } finally {
      refineBtn.disabled = false;
      refineBtn.innerHTML = '<i class="bi bi-pencil-square"></i> Apply to listing';
      if (editor) editor.style.opacity = '1';
    }
  }

  refineBtn?.addEventListener('click', applyRefinement);

  // ── Download zip ──
  document.getElementById('downloadZipBtn')?.addEventListener('click', async () => {
    const btn = document.getElementById('downloadZipBtn');
    btn.disabled = true;
    btn.innerHTML = '<i class="bi bi-hourglass-split"></i> Preparing…';

    try {
      const res = await fetch(`/download-zip/${RESULT_ID}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ listing_text: editor?.innerText || '' }),
      });
      if (!res.ok) throw new Error(`Server error ${res.status}`);

      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = res.headers.get('Content-Disposition')?.match(/filename="(.+)"/)?.[1] || 'listing.zip';
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (e) {
      alert('Download failed: ' + e.message);
    } finally {
      btn.disabled = false;
      btn.innerHTML = '<i class="bi bi-file-zip"></i> Download';
    }
  });

  // ── Publish ──
  document.getElementById('publishBtn')?.addEventListener('click', async () => {
    const btn    = document.getElementById('publishBtn');
    const status = document.getElementById('publishStatus');

    btn.disabled = true;
    btn.innerHTML = '<i class="bi bi-cloud-arrow-up"></i> Publishing…';
    if (status) { status.className = 'publish-status hidden'; }

    try {
      const res = await fetch(`/deploy/${RESULT_ID}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          listing_html: editor?.innerHTML || '',
          listing_text: editorMarkdown(),
        }),
      });
      const data = await res.json();
      if (data.error) throw new Error(data.error);

      if (status) {
        status.className = 'publish-status success';
        status.innerHTML = `Published! <a href="${data.url}" target="_blank">${data.url}</a>`
          + ` &mdash; live in ~60s`;
      }
      btn.innerHTML = '<i class="bi bi-check2"></i> Published';
      btn.classList.add('success');
      loadSidebar();
    } catch (e) {
      if (status) {
        status.className = 'publish-status error';
        status.textContent = 'Publish failed: ' + e.message;
      }
      btn.disabled = false;
      btn.innerHTML = '<i class="bi bi-github"></i> Publish to forsale';
    }
  });
}


/* ════════════════════════════════════════
   YOUR ADS: sidebar and one ad's page
   ════════════════════════════════════════ */
async function loadSidebar() {
  const list = document.getElementById('listingRows');
  if (!list) return;
  try {
    const res = await fetch(`/sidebar?current=${encodeURIComponent(list.dataset.current)}`);
    if (!res.ok) throw new Error(res.status);
    list.innerHTML = await res.text();
  } catch {
    list.innerHTML = '<p class="side-note">Your ads could not be loaded. Reload to try again.</p>';
  }
}
loadSidebar();

const listingActions = document.getElementById('listingActions');
if (listingActions) {
  const btn     = listingActions.querySelector('[data-do]');
  const label   = btn.querySelector('span');
  const cancel  = document.getElementById('listingCancel');
  const message = document.getElementById('listingMessage');
  const first   = label.textContent;
  let armed = false;

  const arm = on => {
    armed = on;
    label.textContent = on ? btn.dataset.confirm : first;
    cancel.classList.toggle('hidden', !on);
  };
  cancel.addEventListener('click', () => arm(false));

  if (sessionStorage.getItem('listingChanged') === listingActions.dataset.slug) {
    message.textContent = 'Done. The public page can take a few minutes to catch up.';
  }
  sessionStorage.removeItem('listingChanged');

  btn.addEventListener('click', async () => {
    message.textContent = '';
    if (!armed) { arm(true); return; }
    arm(false);
    btn.disabled = true;
    label.textContent = btn.dataset.busy;
    try {
      const res = await fetch(`/listing/${listingActions.dataset.slug}`, { method: btn.dataset.do });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || data.detail || `Error ${res.status}`);
      sessionStorage.setItem('listingChanged', listingActions.dataset.slug);
      location.reload();
    } catch (e) {
      message.textContent = e.message;
      btn.disabled = false;
      label.textContent = first;
    }
  });
}
