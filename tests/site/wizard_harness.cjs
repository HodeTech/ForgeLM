'use strict';

// Shared harness for the browser wizard regressions (not a test file: the
// `node --test tests/site/*.test.cjs` glob does not collect it).
//
// It runs the shipped site/js/wizard.js in a VM against a minimal DOM shim
// and exposes the wizard's closure functions through a test-only seam, so the
// tests exercise the real renderers and YAML builder rather than a copy.
//
// The shim is not a browser. It has no CSS, so nothing is hidden or laid out;
// an element keeps one handler per event type, called without an Event; text
// nodes are `{ text }` objects without attributes; `querySelector` takes class
// selectors only; and `bootWizard` replaces `setTimeout` with a no-op. Focus,
// layout and real events are checked in a browser (docs/standards/testing.md).

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '../..');

function element(tag) {
  const node = {
    tag, children: [], attrs: {}, events: {}, className: '',
    appendChild(child) { this.children.push(child); child.parent = this; return child; },
    insertBefore(child, before) {
      const at = before ? this.children.indexOf(before) : this.children.length;
      assert.ok(at >= 0, 'insertBefore: the reference node is not a child, which a browser rejects');
      this.children.splice(at, 0, child);
      child.parent = this;
      return child;
    },
    get parentNode() { return this.parent || null; },
    get nextSibling() {
      const siblings = this.parent ? this.parent.children : [];
      return siblings[siblings.indexOf(this) + 1] || null;
    },
    setAttribute(key, value) { this.attrs[key] = String(value); },
    getAttribute(key) { return Object.hasOwn(this.attrs, key) ? this.attrs[key] : null; },
    hasAttribute(key) { return Object.hasOwn(this.attrs, key); },
    removeAttribute(key) { delete this.attrs[key]; },
    addEventListener(key, handler) { this.events[key] = handler; },
    remove() { this.parent.children = this.parent.children.filter(child => child !== this); this.parent = null; },
    // The wizard only looks elements up by class (`.wizard-error`, `.wizard-input.is-invalid`).
    querySelector(selector) {
      assert.match(selector, /^(?:\.[\w-]+)+$/, `the DOM shim only supports class selectors, got ${selector}`);
      const wanted = selector.slice(1).split('.');
      return descendants(this).find(child => wanted.every(value => hasClass(child, value))) || null;
    }
  };
  node.classList = {
    add(value) { if (!hasClass(node, value)) node.className = `${node.className} ${value}`.trim(); },
    remove(value) { node.className = classes(node).filter(item => item !== value).join(' '); },
    contains(value) { return hasClass(node, value); },
    toggle(value, force) {
      const on = force === undefined ? !hasClass(node, value) : !!force;
      if (on) node.classList.add(value); else node.classList.remove(value);
      return on;
    }
  };
  return node;
}

function classes(node) {
  return (node.className || '').split(' ').filter(Boolean);
}

// Text nodes (`{ text }`) have no class; an element may have several.
function hasClass(node, value) {
  return classes(node).includes(value);
}

function isElement(node) {
  return !Object.hasOwn(node, 'text');
}

// Run the site scripts in *context* and return the wizard's closure functions.
function runWizard(context, { withShared = false } = {}) {
  const files = withShared ? ['_shared.js', 'wizard_defaults.js', 'translations.js'] : ['wizard_defaults.js', 'translations.js'];
  for (const file of files) {
    vm.runInContext(fs.readFileSync(path.join(root, 'site/js', file), 'utf8'), context);
  }
  const marker = '  /* ── Boot ─';
  const source = fs.readFileSync(path.join(root, 'site/js/wizard.js'), 'utf8');
  assert.equal(source.split(marker).length, 2, 'test seam must identify the boot boundary exactly once');
  // Expose closure functions only in the VM; production has no test-only API. With
  // readyState 'loading' the boot code only registers a listener, so nothing runs yet.
  vm.runInContext(source.replace(marker,
    '  window.testWizard = {defaultState, buildYaml, validateStep, coerceForRisk, parseEnvRef, STEP_RENDERERS, STEPS,' +
    ' initWizard};\n' + marker), context);
  return { ...context.window.testWizard, translations: context.window.ForgeLMTranslations };
}

// Without a *locale* every string renders as its i18n key, which the tests
// assert on; with one, the wizard renders that locale's real copy.
function loadWizard(locale) {
  const document = {
    readyState: 'loading', addEventListener() {}, querySelector() { return null; }, createElement: element,
    createElementNS: (_, tag) => element(tag), createTextNode: text => ({ text })
  };
  const window = {};
  if (locale) {
    window.ForgeLMShared = {
      tr: key => {
        const table = window.ForgeLMTranslations[locale];
        return Object.hasOwn(table, key) ? table[key] : key;
      }
    };
  }
  return runWizard(vm.createContext({ window, document, URL }));
}

// The controller: the real initWizard() against the modal skeleton it looks up, with
// focus, getElementById and an in-memory localStorage, so render()'s bookkeeping and
// focus restoration, goNext() and the cross-tab `storage` handler run as on the page.
function bootWizard(saved, { locale } = {}) {
  let active = null;
  const make = tag => {
    const node = element(tag);
    node.focus = options => { active = node; node.focusOptions = options; };
    node.setSelectionRange = (start, end) => { node.selectionStart = start; node.selectionEnd = end; };
    node.contains = other => { for (let cur = other; cur; cur = cur.parent) if (cur === node) return true; return false; };
    Object.defineProperty(node, 'id', { get: () => node.getAttribute('id') || '' });
    return node;
  };
  const selectors = {
    dialog: '.wizard-dialog', pane: '[data-wizard-pane]', yamlOutput: '[data-wizard-yaml-output]',
    yamlPane: '[data-wizard-yaml-pane]', yamlToggle: '[data-wizard-yaml-toggle]', yamlCopy: '[data-wizard-yaml-copy]',
    progress: '[data-wizard-progress]', counterCurrent: '[data-wizard-counter-current]',
    counterTotal: '[data-wizard-counter-total]', stepName: '[data-wizard-step-name]',
    prev: '[data-wizard-prev]', next: '[data-wizard-next]',
    detailToggle: '[data-wizard-detail-toggle]'
  };
  const modal = make('div');
  const parts = {};
  for (const name of Object.keys(selectors)) parts[name] = modal.appendChild(make('div'));
  parts.progress.style = {};
  const nextLabel = parts.next.appendChild(make('span'));
  parts.next.querySelector = () => nextLabel;
  parts.detailToggle.setAttribute('hidden', '');
  const detailLabel = parts.detailToggle.appendChild(make('span'));
  parts.detailToggle.querySelector = () => detailLabel;
  Object.defineProperty(parts.pane, 'innerHTML', {
    set(value) {
      assert.equal(value, '');
      for (const child of parts.pane.children) child.parent = null;  // detached, as in the DOM
      parts.pane.children = [];
    }
  });
  modal.querySelector = selector => parts[Object.keys(selectors).find(name => selectors[name] === selector)] || null;
  // The page ships the dialog hidden; openModal() and closeModal() toggle the attribute.
  const closeButton = modal.appendChild(make('button'));
  Object.assign(modal, {
    querySelectorAll: selector => (selector === '[data-wizard-close]' ? [closeButton] : [])
  });
  modal.setAttribute('hidden', '');
  modal.dataset = {};
  const body = make('body');
  body.style = {};
  const opener = make('button');
  const document = {
    readyState: 'loading', addEventListener() {}, body, createTextNode: text => ({ text }),
    documentElement: { lang: locale || 'en' },
    createElement: make, createElementNS: (_, tag) => make(tag),
    get activeElement() { return active || body; },
    getElementById: id => descendants(modal).find(node => isElement(node) && node.getAttribute('id') === id) || null,
    querySelector: selector => (selector === '[data-wizard-modal]' ? modal
      : selector === '[data-wizard-yaml-output]' ? parts.yamlOutput : null),
    querySelectorAll: selector => (selector === '[data-wizard-open]' ? [opener] : [])
  };
  const storage = new Map(saved ? [['forgelm.wizard.state', JSON.stringify(saved)]] : []);
  const listeners = {};
  const consoleErrors = [];
  const vmConsole = { error: (...args) => consoleErrors.push(args), warn() {} };
  const window = {
    console: vmConsole,
    localStorage: {
      getItem: key => (storage.has(key) ? storage.get(key) : null), setItem: (key, value) => storage.set(key, String(value)),
      removeItem: key => storage.delete(key)
    },
    location: { search: '', pathname: '/quickstart.html' }, history: { replaceState() {} },
    addEventListener: (type, handler) => { listeners[type] = handler; },
    confirm: () => true  // the review step's Reset asks first
  };
  const wizard = runWizard(
    vm.createContext({ window, document, console: vmConsole, URL, URLSearchParams, setTimeout: () => 0 }),
    { withShared: Boolean(locale) }
  );
  wizard.initWizard();
  opener.events.click();
  const byId = id => document.getElementById(id);
  return {
    ...parts, wizard, document, storage, listeners, byId, opener, closeButton, modal, consoleErrors,
    saved: () => JSON.parse(storage.get('forgelm.wizard.state'))
  };
}

function state(wizard, overrides = {}) {
  return Object.assign(wizard.defaultState(), { model: 'org/model', datasetName: 'org/dataset' }, overrides);
}

function descendants(node) {
  return [node, ...(node.children || []).flatMap(descendants)];
}

// The id a renderer gives a field's control: `wizard-field-` and the field in kebab case.
const idFor = field => 'wizard-field-' + field.replace(/[A-Z]/g, c => '-' + c.toLowerCase());

// The nearest ancestor of *node* with class *name*, or null.
function closest(node, name) {
  for (let current = node; current; current = current.parent) if (hasClass(current, name)) return current;
  return null;
}

// Visible text of a node: text nodes, `text:` attributes and nested children.
function textOf(node) {
  if (Object.hasOwn(node, 'text')) return node.text;
  return (node.textContent || '') + (node.children || []).map(textOf).join('');
}

// Render one step into a fresh pane the way the controller's render() does.
// The rerender callback rebuilds the same pane, so a toggle that re-renders
// the step (benchmark, judge, webhook, ...) behaves as it does in the page.
function renderStep(wizard, value, stepId) {
  const pane = element('div');
  const rerender = () => {
    for (const child of pane.children) child.parent = null;
    pane.children = [];
    wizard.coerceForRisk(value);
    wizard.STEP_RENDERERS[stepId](pane, value, rerender, () => {});
  };
  rerender();
  return pane;
}

const RISK_TIERS = ['unknown', 'minimal-risk', 'limited-risk', 'high-risk', 'unacceptable'];

// State overrides that jointly take the conditional branches of every
// renderer: optional gates on and off, both detail modes, the custom-model
// and GaLore paths, all six trainers, and every option card of the
// experience, use-case, dataset-kind and LoRA-method choices.
function scenarios() {
  const out = [];
  for (const riskClassification of RISK_TIERS) {
    for (const detailsVisible of [true, false]) {
      for (const on of [false, true]) {
        out.push({
          riskClassification, detailsVisible, autoRevert: on, benchmarkEnabled: on, judgeEnabled: on,
          webhookEnabled: on, monitoringEnabled: on, syntheticEnabled: on, galoreEnabled: on,
          modelPreset: on ? 'custom' : 'llama3-8b', trainerType: on ? 'grpo' : 'sft'
        });
      }
    }
  }
  for (const trainerType of ['sft', 'dpo', 'orpo', 'simpo', 'kto', 'grpo']) out.push({ trainerType });
  for (const experience of ['beginner', 'expert']) out.push({ experience });
  for (const useCase of ['customer-support', 'code-assistant', 'domain-expert', 'grpo-math', 'medical-qa-tr', 'custom']) {
    out.push({ useCase });
  }
  for (const datasetKind of ['huggingface', 'local-jsonl', 'local-pdf']) out.push({ datasetKind, detailsVisible: true });
  for (const loraMethod of ['lora', 'dora', 'pissa', 'rslora']) out.push({ loraMethod, galoreEnabled: false });
  // After a failed Next: every validated field is invalid, so the error rows render too.
  for (const riskClassification of ['limited-risk', 'high-risk']) {
    out.push({
      riskClassification, attemptedSteps: ['model', 'dataset', 'compliance', 'operations'],
      modelPreset: 'custom', model: '', datasetName: '', benchmarkEnabled: true, benchmarkTasks: '',
      judgeEnabled: true, judgeApiKeyEnv: '', webhookEnabled: true, webhookUrl: '', monitoringEnabled: true,
      monitoringEndpoint: 'env:', monitoringCheckIntervalHours: 0, syntheticEnabled: true,
      syntheticTeacherModel: '', syntheticSeedFile: '', syntheticApiKeyEnv: ''
    });
  }
  return out;
}

module.exports = {
  root, element, loadWizard, bootWizard, state, descendants, textOf, hasClass, isElement, renderStep, RISK_TIERS,
  scenarios, idFor, closest
};
