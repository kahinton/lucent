/* Guided provider setup — progressive enhancement over the setup wizard JSON API.
 *
 * Every step is a server-side transition (/setup/wizard/*). This script only
 * collects input, posts it with the double-submit CSRF token, and swaps the
 * visible panel to whatever step the server now reports. Panels are rendered by
 * the template and kept in the DOM, so going Back never destroys what was typed.
 *
 * The API key is never written anywhere except the password input the operator
 * typed into, and it is cleared from the DOM as soon as the provider accepts it.
 */
(function () {
    'use strict';

    var stateEl = document.getElementById('wizard-state');
    if (!stateEl) return;
    var state = {};
    try { state = JSON.parse(stateEl.textContent || '{}'); } catch (err) { state = {}; }

    var csrfMeta = document.querySelector('meta[name="csrf-token"]');
    var csrf = csrfMeta ? csrfMeta.getAttribute('content') : '';

    var panels = Array.prototype.slice.call(document.querySelectorAll('[data-panel]'));
    var providerNameNodes = Array.prototype.slice.call(document.querySelectorAll('[data-provider-name]'));
    var stepper = document.getElementById('wizard-stepper');
    var viewHistory = [];
    var currentView = state.step || 'provider';

    function panel(name) {
        for (var i = 0; i < panels.length; i += 1) {
            if (panels[i].getAttribute('data-panel') === name) return panels[i];
        }
        return null;
    }

    function showPanel(name, push) {
        if (!panel(name)) return;
        if (push && name !== currentView) viewHistory.push(currentView);
        currentView = name;
        panels.forEach(function (node) {
            node.hidden = node.getAttribute('data-panel') !== name;
        });
        syncStepper();
        try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (err) { window.scrollTo(0, 0); }
    }

    function syncStepper() {
        if (!stepper) return;
        var items = Array.prototype.slice.call(stepper.querySelectorAll('[data-step-item]'));
        var needsKey = state.auth_kind === 'api_key';
        items.forEach(function (item) {
            if (item.getAttribute('data-step-item') === 'credentials') item.hidden = !needsKey;
        });
        var visible = items.filter(function (item) { return !item.hidden; });
        var keys = visible.map(function (item) { return item.getAttribute('data-step-item'); });
        var currentIndex = keys.indexOf(currentView);
        if (currentView === 'done') currentIndex = keys.length;
        visible.forEach(function (item, i) {
            var dot = item.querySelector('[data-step-dot]');
            var label = item.querySelector('[data-step-label]');
            if (dot) dot.textContent = String(i + 1);
            var isActive = i === currentIndex;
            var isDone = currentIndex >= 0 && i < currentIndex;
            paintStep(dot, label, isActive, isDone);
        });
    }

    function paintStep(dot, label, isActive, isDone) {
        if (!dot) return;
        dot.className = 'wizard-step-dot flex h-6 w-6 shrink-0 items-center justify-center rounded-full border text-[11px] font-semibold ' +
            (isDone ? 'border-primary-500 bg-primary-600 text-white'
                : isActive ? 'border-primary-500 bg-primary-50 text-primary-700'
                    : 'border-gray-300 bg-white text-gray-400 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-500');
        if (label) {
            label.className = 'truncate ' + (isActive
                ? 'font-medium text-gray-900 dark:text-gray-100'
                : 'text-gray-500 dark:text-gray-400');
        }
    }

    function setText(root, selector, value) {
        var node = root && root.querySelector(selector);
        if (node) node.textContent = value;
    }

    function showError(node, message) {
        if (!node) return;
        node.textContent = message || '';
        node.classList.toggle('hidden', !message);
    }

    function clearError(node) { showError(node, ''); }

    function post(path, body) {
        return fetch(path, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'X-CSRF-Token': csrf
            },
            body: JSON.stringify(body || {})
        }).then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (data) {
                return { status: response.status, ok: response.ok, data: data };
            });
        });
    }

    function errorMessage(result) {
        var err = result.data && result.data.error;
        if (err && err.message) return err.message;
        return 'Something went wrong. Please try again.';
    }

    function applyState(data) {
        // The finish route returns only the terminal summary; merge it rather
        // than replacing the fields the rest of the page still reads.
        var next = {};
        Object.keys(state).forEach(function (key) { next[key] = state[key]; });
        Object.keys(data || {}).forEach(function (key) { next[key] = data[key]; });
        state = next;
    }

    function providerLabel(id) {
        var entry = (state.providers || []).filter(function (p) { return p.id === id; })[0];
        return entry ? entry.label : id;
    }

    // The server owns the step order and never moves backwards. A panel the
    // operator navigated back to is therefore a review: submitting it again
    // would be rejected as out of order, so we return them to the live step.
    function liveStep(step) { return state.step === step; }

    function returnToLiveStep() {
        if (state.step && state.step !== currentView) showPanel(state.step, true);
    }

    function advanceTo(step, push) {
        if (!step) return;
        providerNameNodes.forEach(function (node) {
            node.textContent = providerLabel(state.provider || '');
        });
        if (step === 'credentials') {
            var wrap = panel('credentials') && panel('credentials').querySelector('[data-cred-base-url-wrap]');
            if (wrap) wrap.classList.toggle('hidden', !state.base_url && state.provider !== 'custom');
            var baseInput = panel('credentials') && panel('credentials').querySelector('#cred-base-url');
            if (baseInput && state.base_url && !baseInput.value) baseInput.value = state.base_url;
        }
        if (step === 'discover') {
            renderDiscoverError();
            showPanel('discover', push);
            runDiscovery();
            return;
        }
        if (step === 'model') {
            renderModels(state.discovered_models || []);
            showPanel('model', push);
            return;
        }
        if (step === 'finish') {
            renderFinish();
            showPanel('finish', push);
            return;
        }
        if (step === 'done') {
            renderDone();
            showPanel('done', push);
            return;
        }
        showPanel(step, push);
    }

    // ── Provider step ──────────────────────────────────────────────────────

    Array.prototype.slice.call(document.querySelectorAll('[data-provider]')).forEach(function (button) {
        button.addEventListener('click', function () {
            var providerId = button.getAttribute('data-provider');
            var errorNode = panel('provider') && panel('provider').querySelector('[data-provider-error]');
            clearError(errorNode);
            var body = { provider: providerId };
            if (button.getAttribute('data-needs-base-url')) {
                var input = document.querySelector('[data-base-url="' + providerId + '"]');
                var value = input ? input.value.trim() : '';
                if (!value) {
                    showError(errorNode, 'Enter the endpoint base URL for this provider.');
                    if (input) input.focus();
                    return;
                }
                body.base_url = value;
            }
            button.disabled = true;
            post('/setup/wizard/provider', body).then(function (result) {
                button.disabled = false;
                if (!result.ok) {
                    showError(errorNode, errorMessage(result));
                    return;
                }
                applyState(result.data);
                advanceTo(result.data.step || 'discover', true);
            }).catch(function () {
                button.disabled = false;
                showError(errorNode, 'Could not reach the setup service. Please try again.');
            });
        });
    });

    // ── Credentials step ───────────────────────────────────────────────────

    var credentialsForm = document.querySelector('[data-credentials-form]');
    if (credentialsForm) {
        credentialsForm.addEventListener('submit', function (event) {
            event.preventDefault();
            var errorNode = panel('credentials') && panel('credentials').querySelector('[data-credentials-error]');
            var keyInput = credentialsForm.querySelector('input[name="api_key"]');
            var baseInput = credentialsForm.querySelector('input[name="base_url"]');
            var key = keyInput ? keyInput.value : '';
            clearError(errorNode);
            if (!liveStep('credentials')) {
                showError(errorNode, 'Setup has already moved past this step. Use Back to change the provider.');
                return;
            }
            if (!key.trim()) {
                showError(errorNode, 'Enter an API key to continue.');
                if (keyInput) keyInput.focus();
                return;
            }
            var body = { api_key: key };
            if (baseInput && baseInput.value.trim()) body.base_url = baseInput.value.trim();
            var submit = credentialsForm.querySelector('button[type="submit"]');
            if (submit) submit.disabled = true;
            post('/setup/wizard/credentials', body).then(function (result) {
                if (submit) submit.disabled = false;
                if (!result.ok) {
                    // Displayed text comes from the server and never contains the key.
                    showError(errorNode, errorMessage(result));
                    return;
                }
                if (keyInput) keyInput.value = '';
                applyState(result.data);
                advanceTo(result.data.step || 'discover', true);
            }).catch(function () {
                if (submit) submit.disabled = false;
                showError(errorNode, 'Could not reach the setup service. Please try again.');
            });
        });
    }

    // ── Discovery step ─────────────────────────────────────────────────────

    function renderDiscoverError() {
        var root = panel('discover');
        if (!root) return;
        var errorNode = root.querySelector('[data-discover-error]');
        var manualWrap = root.querySelector('[data-manual-wrap]');
        if (state.discovery_error) {
            showError(errorNode, state.discovery_error.message || 'Model discovery failed.');
            if (manualWrap) manualWrap.classList.toggle('hidden', !state.manual_entry_allowed);
        } else {
            clearError(errorNode);
            if (manualWrap) manualWrap.classList.toggle('hidden', !state.manual_entry_allowed);
        }
    }

    function runDiscovery() {
        var root = panel('discover');
        if (!root) return;
        if (!liveStep('discover')) {
            returnToLiveStep();
            return;
        }
        var status = root.querySelector('[data-discover-status]');
        var errorNode = root.querySelector('[data-discover-error]');
        var manualWrap = root.querySelector('[data-manual-wrap]');
        var button = root.querySelector('[data-discover-form] button[type="submit"]');
        clearError(errorNode);
        if (status) status.textContent = 'Asking the provider for its model list…';
        if (button) button.disabled = true;
        post('/setup/wizard/discover', {}).then(function (result) {
            if (button) button.disabled = false;
            if (status) status.textContent = '';
            if (!result.ok) {
                showError(errorNode, errorMessage(result));
                return;
            }
            applyState(result.data);
            if (result.data.step === 'model') {
                renderModels(result.data.discovered_models || []);
                showPanel('model', true);
                return;
            }
            // Discovery failed or returned nothing: the server stays on this
            // step with the manual-entry escape hatch enabled.
            state.discovery_error = result.data.discovery_error || { message: 'No models were returned.' };
            state.manual_entry_allowed = !!result.data.manual_entry_allowed;
            renderDiscoverError();
            if (manualWrap) manualWrap.classList.toggle('hidden', !state.manual_entry_allowed);
        }).catch(function () {
            if (button) button.disabled = false;
            if (status) status.textContent = '';
            showError(errorNode, 'Could not reach the setup service. Please try again.');
        });
    }

    var discoverForm = document.querySelector('[data-discover-form]');
    if (discoverForm) {
        discoverForm.addEventListener('submit', function (event) {
            event.preventDefault();
            runDiscovery();
        });
    }

    var manualForm = document.querySelector('[data-manual-form]');
    if (manualForm) {
        manualForm.addEventListener('submit', function (event) {
            event.preventDefault();
            var root = panel('discover');
            var input = manualForm.querySelector('[data-manual-input]');
            var errorNode = root && root.querySelector('[data-manual-error]');
            var modelId = input ? input.value.trim() : '';
            clearError(errorNode);
            if (!liveStep('discover')) {
                returnToLiveStep();
                return;
            }
            if (!modelId) {
                showError(errorNode, 'Enter a model id to continue.');
                if (input) input.focus();
                return;
            }
            post('/setup/wizard/model', { model_id: modelId, manual: '1' }).then(function (result) {
                if (!result.ok) {
                    showError(errorNode, errorMessage(result));
                    return;
                }
                applyState(result.data);
                advanceTo(result.data.step || 'finish', true);
            }).catch(function () {
                showError(errorNode, 'Could not reach the setup service. Please try again.');
            });
        });
    }

    // ── Model step ─────────────────────────────────────────────────────────

    function renderModels(models) {
        var root = panel('model');
        if (!root) return;
        var list = root.querySelector('[data-model-list]');
        var count = root.querySelector('[data-model-count]');
        if (count) count.textContent = String(models.length);
        if (list) {
            list.innerHTML = '';
            models.forEach(function (model, index) {
                var label = document.createElement('label');
                label.className = 'model-row flex items-start gap-3 p-3 cursor-pointer hover:bg-gray-50 dark:hover:bg-gray-800 transition-colors';
                label.setAttribute('data-model-row', '');
                label.setAttribute('data-model-id', model.id || '');
                label.setAttribute('data-model-label', model.label || model.id || '');

                var radio = document.createElement('input');
                radio.type = 'radio';
                radio.name = 'model_id';
                radio.value = model.id || '';
                radio.className = 'mt-0.5 h-4 w-4 border-gray-300 text-primary-600 focus:ring-primary-500';
                if (state.selected_model && state.selected_model.id === model.id) radio.checked = true;

                var body = document.createElement('span');
                body.className = 'min-w-0 flex-1';
                var head = document.createElement('span');
                head.className = 'flex flex-wrap items-center gap-2';
                var name = document.createElement('span');
                name.className = 'text-sm font-medium text-gray-900 dark:text-gray-100';
                name.textContent = model.label || model.id || '';
                head.appendChild(name);
                if (index === 0) {
                    var badge = document.createElement('span');
                    badge.className = 'rounded-full bg-primary-50 dark:bg-primary-900/30 px-2 py-0.5 text-[11px] text-primary-700 dark:text-primary-300';
                    badge.textContent = 'Recommended';
                    head.appendChild(badge);
                }
                var idLine = document.createElement('span');
                idLine.className = 'mt-0.5 block truncate text-xs text-gray-500 dark:text-gray-400';
                idLine.textContent = model.id || '';
                body.appendChild(head);
                body.appendChild(idLine);
                if (model.context_window) {
                    var ctx = document.createElement('span');
                    ctx.className = 'mt-0.5 block text-[11px] text-gray-400 dark:text-gray-500';
                    ctx.textContent = model.context_window + ' token context';
                    body.appendChild(ctx);
                }
                label.appendChild(radio);
                label.appendChild(body);
                if (list) list.appendChild(label);
            });
        }
        applyModelFilter();
    }

    var modelSearch = document.querySelector('[data-model-search]');
    function applyModelFilter() {
        var root = panel('model');
        if (!root) return;
        var query = modelSearch ? modelSearch.value.trim().toLowerCase() : '';
        var rows = Array.prototype.slice.call(root.querySelectorAll('[data-model-row]'));
        var shown = 0;
        rows.forEach(function (row) {
            var haystack = ((row.getAttribute('data-model-id') || '') + ' ' + (row.getAttribute('data-model-label') || '')).toLowerCase();
            var visible = !query || haystack.indexOf(query) !== -1;
            row.hidden = !visible;
            if (visible) shown += 1;
        });
        var empty = root.querySelector('[data-model-empty]');
        if (empty) empty.classList.toggle('hidden', shown !== 0);
    }
    if (modelSearch) modelSearch.addEventListener('input', applyModelFilter);

    var modelForm = document.querySelector('[data-model-form]');
    if (modelForm) {
        modelForm.addEventListener('submit', function (event) {
            event.preventDefault();
            var root = panel('model');
            var errorNode = root && root.querySelector('[data-model-error]');
            var checked = root && root.querySelector('input[name="model_id"]:checked');
            clearError(errorNode);
            if (!liveStep('model')) {
                returnToLiveStep();
                return;
            }
            if (!checked) {
                showError(errorNode, 'Select a model to continue.');
                return;
            }
            var submit = modelForm.querySelector('button[type="submit"]');
            if (submit) submit.disabled = true;
            post('/setup/wizard/model', { model_id: checked.value }).then(function (result) {
                if (submit) submit.disabled = false;
                if (!result.ok) {
                    showError(errorNode, errorMessage(result));
                    return;
                }
                applyState(result.data);
                advanceTo(result.data.step || 'finish', true);
            }).catch(function () {
                if (submit) submit.disabled = false;
                showError(errorNode, 'Could not reach the setup service. Please try again.');
            });
        });
    }

    // ── Finish step ────────────────────────────────────────────────────────

    function renderFinish() {
        var root = panel('finish');
        if (!root) return;
        setText(root, '[data-finish-provider]', providerLabel(state.provider || ''));
        setText(root, '[data-finish-model-label]', state.selected_model ? (state.selected_model.label || state.selected_model.id) : '—');
        setText(root, '[data-finish-model-id]', state.selected_model ? state.selected_model.id : '—');
    }

    var finishButton = document.querySelector('[data-finish-button]');
    if (finishButton) {
        finishButton.addEventListener('click', function () {
            var root = panel('finish');
            var errorNode = root && root.querySelector('[data-finish-error]');
            clearError(errorNode);
            finishButton.disabled = true;
            post('/setup/wizard/finish', {}).then(function (result) {
                finishButton.disabled = false;
                if (!result.ok) {
                    showError(errorNode, errorMessage(result));
                    return;
                }
                state.step = 'done';
                state.result = result.data.result || state.result;
                renderDone();
                showPanel('done', true);
            }).catch(function () {
                finishButton.disabled = false;
                showError(errorNode, 'Could not reach the setup service. Please try again.');
            });
        });
    }

    function renderDone() {
        var root = panel('done');
        if (!root || !state.result) return;
        var provider = state.result.provider || state.provider || 'Your provider';
        var model = state.result.model_id || (state.selected_model && state.selected_model.id) || 'the model';
        var line = root.querySelector('[data-done-line]');
        if (line) {
            line.textContent = provider + ' is ready, and ' + model + ' is the organization default.';
        }
    }

    // ── Back navigation ────────────────────────────────────────────────────

    Array.prototype.slice.call(document.querySelectorAll('[data-back]')).forEach(function (button) {
        button.addEventListener('click', function () {
            if (viewHistory.length) {
                var previous = viewHistory.pop();
                showPanel(previous, false);
            } else {
                showPanel('provider', false);
            }
        });
    });

    // ── Init ───────────────────────────────────────────────────────────────

    syncStepper();
    if (currentView === 'discover') runDiscovery();
})();
