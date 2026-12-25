(function () {
    'use strict';

    document.addEventListener('DOMContentLoaded', function () {
        const box = document.getElementById('nogon-drain-box');
        if (!box) return;

        const statusUrl = box.getAttribute('data-status-url');
        const msgQueueCount = box.getAttribute('data-i18n-queue-count') || 'article(s) en file d\'attente';
        const msgLiveUpdate = box.getAttribute('data-i18n-live-update') || 'Actualisation en direct';
        const progressWrapper = document.getElementById('drain-progress-wrapper');
        const startWrapper = document.getElementById('drain-start-wrapper');
        const bar = document.getElementById('drain-bar');
        const statusText = document.getElementById('drain-status-text');
        const detailText = document.getElementById('drain-detail-text');
        const queueSizeText = document.getElementById('queue-size-text');

        let interval = null;

        function setDoneMessage(text) {
            if (!startWrapper || !text) return;
            let msgEl = document.getElementById('drain-done-message');
            if (!msgEl) {
                msgEl = document.createElement('p');
                msgEl.id = 'drain-done-message';
                msgEl.style.color = '#047857';
                msgEl.style.fontWeight = 'bold';
                msgEl.style.margin = '10px 0';
                startWrapper.insertBefore(msgEl, startWrapper.firstChild);
            }
            msgEl.textContent = text;
        }

        function updateUI(d) {
            if (queueSizeText && d.queue_size !== undefined) {
                queueSizeText.textContent = d.queue_size + ' ' + msgQueueCount;
            }

            if (d.running) {
                if (progressWrapper) progressWrapper.style.display = 'block';
                if (startWrapper) startWrapper.style.display = 'none';

                const pct = d.pct !== undefined ? d.pct : 0;
                if (bar) {
                    bar.style.width = Math.max(2, Math.min(100, pct)) + '%';
                    bar.textContent = pct + '%';
                }
                if (statusText) {
                    statusText.textContent = '⏳ ' + (d.processed || 0) + ' / ' + (d.total || 0) +
                        ' (' + pct + '%) — ' + (d.rate || 0) + ' art/s — ~' + (d.eta_min || 0) + ' min';
                }
                if (detailText) {
                    detailText.textContent = '(+' + (d.sent || 0) + ' | ' + (d.conflict || 0) + ' (409) | ' +
                        (d.failed || 0) + ' retry | ' + (d.dead || 0) + ' dead) — ';
                    const em = document.createElement('em');
                    em.textContent = msgLiveUpdate;
                    detailText.appendChild(em);
                }
            } else {
                if (progressWrapper) progressWrapper.style.display = 'none';
                if (startWrapper) startWrapper.style.display = 'block';

                if (d.message) {
                    setDoneMessage('✅ ' + d.message);
                }
                if (interval) {
                    clearInterval(interval);
                    interval = null;
                }
            }
        }

        function poll() {
            fetch(statusUrl, {
                headers: { 'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest' }
            })
            .then(function (res) {
                if (!res.ok) {
                    throw new Error('HTTP ' + res.status);
                }
                return res.json();
            })
            .then(updateUI)
            .catch(function (err) {
                if (window.console && typeof console.warn === 'function') {
                    console.warn('Nogon drainStatus:', err);
                }
            });
        }

        poll();
        interval = setInterval(poll, 2500);
    });
})();
