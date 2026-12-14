/*
 * Shared workflow-builder step wiring (create and edit forms).
 *
 * Each step card owns one kind (agent / script / decision / fusion /
 * user_interaction). The kind selector at the top of the card decides which
 * field groups are visible; every other group is hidden *and disabled*, so a
 * field the user cannot see is never submitted.
 *
 * The step posts a single `action_payload_json` built here from the visible
 * controls. That payload is the only description of the step the server uses:
 * a script payload contains no agent_type and always carries its
 * sandbox_template_id and execution_config.
 *
 * Used by workflow_new.html (create) and schedule_detail.html (edit):
 * lucentDecisionUI.wireStep(card, opts) for every card, syncStep(card, opts)
 * whenever the kind or agent select changes.
 */

(function () {
    'use strict';

    var TYPE_CONFIG = {
        noul: {
            hint: 'Probability (0–100%) that the condition in the instructions is true.',
            criteriaHidden: true,
            minHidden: false,
        },
        score: {
            hint: 'Rates the work against an ordered scale — the answer is a scale position.',
            criteriaHidden: false,
            minHidden: false,
        },
        choice: {
            hint: 'Pick exactly one option from a list — classification output; no threshold.',
            criteriaHidden: false,
            minHidden: true,
        },
    };

    var DESCRIPTION_LABEL = {
        agent: 'Instructions',
        script: 'Description',
        decision: 'Description',
        fusion: 'Description',
        user_interaction: 'Handoff message',
    };

    function templateRow(templateId) {
        var tpl = document.getElementById(templateId);
        return tpl ? tpl.content.querySelector('.decision-question-row') : null;
    }

    function questionRows(root) {
        return Array.prototype.slice.call(root.querySelectorAll('.decision-question-row'));
    }

    function styleButtons(scope) {
        scope.querySelectorAll('button:disabled').forEach(function (button) {
            button.classList.add('cursor-not-allowed', 'opacity-30');
        });
        scope.querySelectorAll('button:not(:disabled)').forEach(function (button) {
            button.classList.remove('cursor-not-allowed', 'opacity-30');
        });
    }

    function syncCount(root) {
        var counter = root.querySelector('input[name="action_decision_q_count"]');
        if (counter) counter.value = String(questionRows(root).length);
    }

    function applyType(row) {
        var select = row.querySelector('.decision-question-type');
        if (!select) return;
        var cfg = TYPE_CONFIG[select.value] || TYPE_CONFIG.noul;
        var hint = row.querySelector('.decision-type-hint');
        if (hint) hint.textContent = cfg.hint;
        var criteriaWrap = row.querySelector('.decision-criteria-field');
        if (criteriaWrap) {
            criteriaWrap.classList.toggle('hidden', cfg.criteriaHidden);
        }
        var minWrap = row.querySelector('.decision-min-field');
        if (minWrap) {
            minWrap.classList.toggle('hidden', cfg.minHidden);
            if (cfg.minHidden) {
                var minInput = row.querySelector('input[name="decision_q_min"]');
                if (minInput) minInput.value = '';
            }
        }
    }

    function refreshQuestionLabels(root) {
        var rows = questionRows(root);
        rows.forEach(function (row, index) {
            var badge = row.querySelector('.decision-question-index');
            if (badge) badge.textContent = 'Question ' + (index + 1);
            var up = row.querySelector('.move-decision-question-up');
            var down = row.querySelector('.move-decision-question-down');
            var remove = row.querySelector('.remove-decision-question');
            if (up) up.disabled = index === 0;
            if (down) down.disabled = index === rows.length - 1;
            if (remove) remove.disabled = rows.length === 1;
            styleButtons(row);
        });
        syncCount(root);
    }

    function wireQuestionRow(root, row, opts) {
        if (row.__decisionWired) return;
        row.__decisionWired = true;
        var up = row.querySelector('.move-decision-question-up');
        var down = row.querySelector('.move-decision-question-down');
        var remove = row.querySelector('.remove-decision-question');
        var container = row.closest('.decision-questions');
        if (up) up.addEventListener('click', function () {
            var previous = row.previousElementSibling;
            if (container && previous && previous.matches('.decision-question-row')) {
                container.insertBefore(row, previous);
            }
            refreshQuestionLabels(root);
            if (opts.onDirty) opts.onDirty();
        });
        if (down) down.addEventListener('click', function () {
            var next = row.nextElementSibling;
            if (container && next && next.matches('.decision-question-row')) {
                container.insertBefore(next, row);
            }
            refreshQuestionLabels(root);
            if (opts.onDirty) opts.onDirty();
        });
        if (remove) remove.addEventListener('click', function () {
            if (questionRows(root).length === 1) return;
            row.remove();
            refreshQuestionLabels(root);
            if (opts.onDirty) opts.onDirty();
        });
        var typeSelect = row.querySelector('.decision-question-type');
        if (typeSelect) typeSelect.addEventListener('change', function () {
            applyType(row);
            if (opts.onDirty) opts.onDirty();
        });
        applyType(row);
    }

    function addQuestion(root, opts) {
        var container = root.querySelector('.decision-questions');
        var source = templateRow(opts.templateId);
        if (!container || !source) return;
        var row = source.cloneNode(true);
        container.appendChild(row);
        wireQuestionRow(root, row, opts);
        refreshQuestionLabels(root);
        if (opts.onDirty) opts.onDirty();
        var nameInput = row.querySelector('input[name="decision_q_name"]');
        if (nameInput) nameInput.focus();
    }

    function fullModelOptions(model, opts) {
        if (!model.__fullOptions) {
            model.__fullOptions = opts.modelOptionsSeed
                ? opts.modelOptionsSeed
                : Array.prototype.slice.call(model.options).map(function (option) {
                    return option.cloneNode(true);
                });
        }
        return model.__fullOptions;
    }

    function setModelOptions(root, opts, decisionMode) {
        var model = root.querySelector(opts.modelSelector);
        if (!model) return;
        if (!!model.__decisionSwapped === !!decisionMode) return;
        var all = fullModelOptions(model, opts);
        var previous = model.value;
        model.innerHTML = '';
        var options = decisionMode
            ? all.filter(function (option) { return (option.dataset.modelClass || '') === 'decision'; })
            : all;
        if (decisionMode) {
            var fallback = document.createElement('option');
            fallback.value = '';
            fallback.textContent = 'Daemon decision default (resolves at dispatch)';
            options = [fallback].concat(options);
        }
        options.forEach(function (option) { model.appendChild(option.cloneNode(true)); });
        var restored = false;
        if (previous) {
            for (var i = 0; i < model.options.length; i++) {
                if (model.options[i].value === previous) {
                    model.value = previous;
                    restored = true;
                    break;
                }
            }
        }
        if (!restored) model.value = model.options.length ? model.options[0].value : '';
        model.__decisionSwapped = !!decisionMode;
        if (opts.onModelSwap) opts.onModelSwap(root);
    }

    function kindOf(root, opts) {
        var select = root.querySelector(opts.kindSelector || '.step-kind-select');
        return select ? (select.value || 'agent') : 'agent';
    }

    function setAgentValue(agent, value) {
        for (var i = 0; i < agent.options.length; i++) {
            if (agent.options[i].value === value) {
                agent.selectedIndex = i;
                return true;
            }
        }
        return false;
    }

    /* Show only the current kind's groups, and disable everything else so a
       hidden control cannot be submitted. */
    function applyKind(root, opts) {
        var kind = kindOf(root, opts);
        root.dataset.stepKind = kind;
        root.querySelectorAll('[data-show-for]').forEach(function (group) {
            var show = (group.dataset.showFor || '').split(/\s+/).indexOf(kind) !== -1;
            group.hidden = !show;
            group.classList.toggle('hidden', !show);
            group.querySelectorAll('input, select, textarea').forEach(function (control) {
                control.disabled = !show;
            });
            group.querySelectorAll('button').forEach(function (button) {
                if (!show) button.disabled = true;
            });
        });

        var prompt = root.querySelector('textarea[data-field="prompt"]');
        if (prompt) prompt.required = kind === 'agent';
        var descriptionLabel = root.querySelector('.step-description-label');
        if (descriptionLabel) {
            descriptionLabel.textContent = DESCRIPTION_LABEL[kind] || 'Description';
        }

        var agent = root.querySelector(opts.agentSelector);
        if (agent) {
            if (kind === 'decision') {
                if (agent.value !== 'decision-step') {
                    root.__lastAgent = agent.value;
                    setAgentValue(agent, 'decision-step');
                }
            } else if (agent.value === 'decision-step') {
                var restored = root.__lastAgent ? setAgentValue(agent, root.__lastAgent) : false;
                if (!restored) {
                    for (var i = 0; i < agent.options.length; i++) {
                        if (agent.options[i].value !== 'decision-step') {
                            agent.selectedIndex = i;
                            break;
                        }
                    }
                }
                root.__lastAgent = null;
            }
        }

        setModelOptions(root, opts, kind === 'decision');
    }

    function syncStep(root, opts) {
        var kind = kindOf(root, opts);
        var details = root.querySelector('.decision-step-details');
        if (details) {
            details.hidden = kind !== 'decision';
            if (kind === 'decision') details.open = true;
        }
        var mode = root.querySelector('input[name="action_decision_mode"]');
        if (mode) mode.value = kind === 'decision' ? 'builder' : '';
        applyKind(root, opts);
        if (kind === 'decision') refreshQuestionLabels(root);
    }

    function resetDecision(root, opts) {
        questionRows(root).forEach(function (row) { row.remove(); });
        var container = root.querySelector('.decision-questions');
        var source = templateRow(opts.templateId);
        if (container && source) {
            var row = source.cloneNode(true);
            container.appendChild(row);
            wireQuestionRow(root, row, opts);
        }
        var onFail = root.querySelector('select[name="action_decision_on_fail"]');
        if (onFail) onFail.value = '';
        var state = root.querySelector('textarea[name="action_decision_state_json"]');
        if (state) state.value = '';
        var raw = root.querySelector('textarea[name="action_decision_config_json"]');
        if (raw) raw.value = '';
        var mode = root.querySelector('input[name="action_decision_mode"]');
        if (mode) mode.value = '';
        refreshQuestionLabels(root);
    }

    /* ── Step payload ─────────────────────────────────────────────────────
       The server reads this object and nothing else about the step, so it
       must describe exactly the kind's own fields. */

    function fieldValue(root, name) {
        var el = root.querySelector('[data-field="' + name + '"]');
        return el ? el.value : '';
    }

    function trimmedField(root, name) {
        return fieldValue(root, name).trim();
    }

    function jsonField(root, name, label) {
        var raw = fieldValue(root, name).trim();
        if (!raw) return null;
        try {
            return JSON.parse(raw);
        } catch (err) {
            throw new Error(label + ' is not valid JSON: ' + err.message);
        }
    }

    function decisionQuestions(root) {
        return questionRows(root).map(function (row) {
            var read = function (selector) {
                var el = row.querySelector(selector);
                return el ? el.value : '';
            };
            return {
                name: read('input[name="decision_q_name"]'),
                type: read('.decision-question-type') || 'noul',
                instructions: read('textarea[name="decision_q_instructions"]'),
                criteria: read('textarea[name="decision_q_criteria"]'),
                min: read('input[name="decision_q_min"]'),
            };
        });
    }

    function scriptConfig(root) {
        var advanced = jsonField(root, 'script-advanced', 'Advanced script config');
        var config = advanced && typeof advanced === 'object' ? advanced : {};
        var source = fieldValue(root, 'script-source') || 'inline';
        config.source = source;
        var interpreter = trimmedField(root, 'script-interpreter');
        if (interpreter) config.interpreter = interpreter;
        else delete config.interpreter;
        // The body is carried verbatim — never trimmed, never re-encoded.
        var body = fieldValue(root, 'script-body');
        if (source === 'inline' || body) config.script = body;
        return config;
    }

    function serializeStep(root, opts) {
        var kind = kindOf(root, opts);
        var payload = {
            kind: kind,
            title: trimmedField(root, 'title'),
            description: fieldValue(root, 'prompt'),
            stage: trimmedField(root, 'stage'),
        };

        if (kind === 'agent' || kind === 'decision' || kind === 'fusion') {
            payload.model = fieldValue(root, opts.modelSelector);
            payload.reasoning_effort = trimmedField(root, 'reasoning');
        }

        if (kind === 'agent') {
            payload.agent_type = fieldValue(root, opts.agentSelector) || 'code';
            payload.agent_definition_id = trimmedField(root, 'agent-definition');
        }

        if (kind === 'decision') {
            payload.agent_type = 'decision-step';
            payload.decision = {
                raw_json: fieldValue(root, '[name="action_decision_config_json"]'),
                on_fail: fieldValue(root, '[name="action_decision_on_fail"]'),
                state_json: fieldValue(root, '[name="action_decision_state_json"]'),
                questions: decisionQuestions(root),
            };
        }

        if (kind === 'agent' || kind === 'script') {
            payload.sandbox_template_id = trimmedField(root, 'sandbox-template');
            payload.sandbox_config_json = fieldValue(root, 'sandbox-config-json');
            payload.timeout_seconds = trimmedField(root, 'timeout');
            payload.repo_url = trimmedField(root, 'repo-url');
            payload.branch = trimmedField(root, 'branch');
            payload.output_mode = trimmedField(root, 'output-mode');
            payload.commit_approved = fieldValue(root, 'commit-approved') === 'true';
            payload.reuse_sandbox = fieldValue(root, 'reuse-sandbox') === 'true';
        }

        if (kind === 'agent' || kind === 'script' || kind === 'fusion') {
            payload.output_schema_json = fieldValue(root, 'output-schema');
            payload.output_failure = fieldValue(root, 'output-failure') || 'fallback';
            payload.output_retries = trimmedField(root, 'output-retries') || '1';
        }

        if (kind === 'script') {
            if (!payload.sandbox_template_id) {
                throw new Error('A script step needs an approved sandbox template.');
            }
            var config = scriptConfig(root);
            if (config.source === 'inline' && !String(config.script || '').trim()) {
                throw new Error('A script step with an inline source needs a script body.');
            }
            payload.execution_config = config;
        }

        if (kind === 'fusion') {
            var fusion = jsonField(root, 'fusion-config', 'Fusion config');
            if (!fusion || typeof fusion !== 'object') {
                throw new Error('A fusion step needs a fusion config object.');
            }
            payload.fusion_config = fusion;
        }

        if (kind === 'user_interaction') {
            payload.interaction_type = fieldValue(root, 'interaction-type') || 'handoff';
            payload.requires_response = fieldValue(root, 'requires-response') === 'true';
            payload.response_prompt = trimmedField(root, 'response-prompt');
        }

        return payload;
    }

    function stepError(root, message) {
        var el = root.querySelector('.step-payload-error');
        if (!message) {
            if (el) el.remove();
            return;
        }
        if (!el) {
            el = document.createElement('p');
            el.className = 'step-payload-error mt-2 rounded-lg bg-red-50 px-3 py-2 text-xs font-medium text-red-700';
            root.insertBefore(el, root.firstChild);
        }
        el.textContent = message;
    }

    function writePayload(root, opts, quiet) {
        var target = root.querySelector('input[name="action_payload_json"]');
        if (!target) return true;
        try {
            target.value = JSON.stringify(serializeStep(root, opts));
            target.disabled = false;
            stepError(root, '');
            return true;
        } catch (err) {
            // Never leave a stale payload behind for a step the author is
            // mid-edit: an incomplete step must not post its previous shape.
            target.value = '';
            if (!quiet) {
                stepError(root, err.message || 'This step is incomplete.');
            }
            return false;
        }
    }

    function collectPayloads(form, opts) {
        var ok = true;
        form.querySelectorAll(opts.stepSelector).forEach(function (root) {
            if (!writePayload(root, opts)) ok = false;
        });
        return ok;
    }

    function hookForm(root, opts) {
        var form = root.closest('form');
        if (!form || form.__lucentStepPayload) return;
        form.__lucentStepPayload = true;
        form.addEventListener('submit', function (event) {
            var rawToggle = form.querySelector('input[name="use_raw_json"]');
            if (rawToggle && rawToggle.checked) return;
            if (!collectPayloads(form, opts)) {
                event.preventDefault();
                event.stopImmediatePropagation();
                var firstError = form.querySelector('.step-payload-error');
                if (firstError) firstError.scrollIntoView({ block: 'center' });
            }
        }, true);
        var refreshRow = function (target) {
            var row = target && target.closest ? target.closest(opts.stepSelector) : null;
            if (row) writePayload(row, opts, true);
            return row;
        };
        form.addEventListener('input', function (event) {
            var row = refreshRow(event.target);
            // Keep the script body's character count honest while typing: the
            // label is the only signal that the body is stored verbatim.
            if (
                row &&
                event.target.matches &&
                event.target.matches('[data-field="script-body"]')
            ) {
                var count = row.querySelector('[data-script-count]');
                if (count) {
                    count.textContent =
                        event.target.value.length + ' chars — saved exactly as written';
                }
            }
        });
        form.addEventListener('change', function (event) { refreshRow(event.target); });
    }

    function wireStep(root, opts) {
        questionRows(root).forEach(function (row) { wireQuestionRow(root, row, opts); });
        var addButton = root.querySelector('.add-decision-question');
        if (addButton) addButton.addEventListener('click', function () { addQuestion(root, opts); });

        var kindSelect = root.querySelector(opts.kindSelector || '.step-kind-select');
        if (kindSelect) {
            kindSelect.addEventListener('change', function () {
                syncStep(root, opts);
                if (opts.onDirty) opts.onDirty();
            });
        }

        hookForm(root, opts);
        syncStep(root, opts);
        refreshQuestionLabels(root);
        writePayload(root, opts, true);
    }

    window.lucentDecisionUI = {
        wireStep: wireStep,
        syncStep: syncStep,
        syncDecision: syncStep,
        resetDecision: resetDecision,
        addQuestion: addQuestion,
        serializeStep: serializeStep,
        collectPayloads: collectPayloads,
    };
})();
