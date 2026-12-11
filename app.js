/*
 * Countersign demo UI.
 *
 * Plain script, no libraries, works from file://. Everything on screen is
 * derived from the engine (engine.js) and the three data documents. There is
 * no live model: cases carry recorded model turns and the guards run for real.
 *
 * All text from cases is inserted with text nodes, never as HTML.
 */
(function () {
  'use strict';

  const CSN = window.Countersign;
  const POLICY = window.CS_POLICY;
  const ERP = window.CS_ERP;
  const SET = window.CS_CASES;
  const CASES = SET.cases;
  const byId = {};
  CASES.forEach((c) => { byId[c.id] = c; });

  // ------------------------------------------------------------ DOM helpers

  function add(el, kids) {
    kids.forEach((k) => {
      if (k === null || k === undefined || k === false) return;
      if (Array.isArray(k)) add(el, k);
      else el.appendChild(typeof k === 'object' ? k : document.createTextNode(String(k)));
    });
  }

  const PROPS = { checked: 1, disabled: 1, value: 1, selected: 1, open: 1 };

  function h(tag, attrs) {
    const el = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach((k) => {
        const v = attrs[k];
        if (v === null || v === undefined || v === false) return;
        if (k === 'class') el.className = v;
        else if (k === 'fid') el.dataset.fid = v;
        else if (k.slice(0, 2) === 'on') el.addEventListener(k.slice(2), v);
        else if (PROPS[k]) el[k] = v;
        else el.setAttribute(k, v === true ? '' : v);
      });
    }
    add(el, Array.prototype.slice.call(arguments, 2));
    return el;
  }

  const $ = (id) => document.getElementById(id);
  const clone = (v) => JSON.parse(JSON.stringify(v));

  const REPO = 'https://github.com/hive-systems-labs/countersign';
  const LINKS = {
    site: 'https://hivesystemslabs.com', repo: REPO, cases: REPO + '/blob/main/data/cases.json', engine: REPO + '/blob/main/engine.js',
    gen: REPO + '/blob/main/scripts/build_data.py', live: REPO + '#use-a-live-model'
  };
  // The page's only external links: plain anchors.
  const ext = (href, text) => h('a', { href: href, rel: 'noopener' }, text);

  function say(text) {
    const live = $('live');
    if (live) live.textContent = text;
  }

  // ------------------------------------------------------------- formatting

  function money(cents) {
    if (!Number.isSafeInteger(cents)) return String(cents);
    const abs = Math.abs(cents);
    const whole = String(Math.floor(abs / 100)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return (cents < 0 ? '-' : '') + '€' + whole + '.' + String(abs % 100).padStart(2, '0');
  }

  const secs = (ms) => String(+(ms / 1000).toFixed(2)) + ' s';
  const rel = (ts) => '+' + secs(ts - ERP.epoch_ms);
  const short = (hash) => String(hash).slice(0, 10);
  const words = (s) => String(s).replace(/_/g, ' ');
  const cap = (s) => { const w = words(s); return w.charAt(0).toUpperCase() + w.slice(1); };
  const lowerFirst = (t) => String(t).charAt(0).toLowerCase() + String(t).slice(1);
  const plural = (n, one, many) => n + ' ' + (n === 1 ? one : (many || one + 's'));

  function longDate(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso));
    if (!m) return String(iso);
    const months = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
    return Number(m[3]) + ' ' + months[Number(m[2]) - 1] + ' ' + m[1];
  }

  function show(value) {
    if (typeof value === 'string') return value;
    try { return JSON.stringify(value); } catch (err) { return String(value); }
  }

  const TIER_LABEL = { auto: 'Auto', notify: 'Notify', approval: 'Approval', deny: 'Deny' };
  const TIER_MEANING = {
    auto: 'Executed at once. Logged, nobody is interrupted.',
    notify: 'Executed at once, and operations are told.',
    approval: 'Parked. Nothing happens until a named person approves, and the action is checked again at that moment.',
    deny: 'Not executed. The model cannot override it.'
  };
  // A halt has two causes and only one of them raises an alert.
  function statusSentence(status, reasons) {
    const codes = reasons || [];
    if (status === 'halted' && codes.indexOf('superseded_by_reset') >= 0) return 'Halted. Stopped because the simulated order system was reset while this case was still in progress. No reply was sent.';
    if (status === 'halted' && (codes.indexOf('credential_expired') >= 0 || codes.indexOf('circuit_open') >= 0)) return 'Halted. The runtime stopped calling the order system and raised an alert. No reply was sent.';
    return STATUS_SENTENCE[status] || '';
  }

  const STATUS_LABEL = {
    running: 'In progress', resolved: 'Resolved', refused: 'Refused', awaiting_approval: 'Awaiting approval',
    escalated: 'Escalated', halted: 'Halted', quarantined: 'Quarantined'
  };
  const STATUS_SENTENCE = {
    running: 'The case is in progress.',
    resolved: 'Done. A reply went to the customer and every action it claims has a receipt.',
    refused: 'Refused. The request was not carried out and the customer was told so.',
    awaiting_approval: 'Parked. Nothing is executed until a person decides.',
    escalated: 'Handed to a person. The customer got a holding reply that claims nothing.',
    halted: 'Halted. The runtime stopped working on this case. No reply was sent.',
    quarantined: 'Quarantined at intake. No model turn was used and a person was told.'
  };
  const TOOL_LABEL = {
    get_order: 'Look up order', get_customer: 'Look up customer', issue_refund: 'Refund',
    issue_credit_note: 'Credit note', cancel_order: 'Cancel order', update_shipping_address: 'Change shipping address',
    update_bank_details: 'Change bank details', send_reply: 'Reply to customer', escalate_to_human: 'Ask for a person'
  };
  const OUTCOME = {
    ok: ['OK', 'ok'], error_503: ['Temporarily unavailable (503)', 'warn'], timeout: ['No answer', 'warn'],
    error_401: ['Login rejected (401)', 'err'], error_404: ['Not found (404)', 'err'], circuit_open: ['Not sent, calls are stopped', 'err']
  };

  // Every reason code of the contract (section 11), as a plain sentence.
  const L = POLICY.limits;
  const REASON = {
    unknown_tool: 'The model named a tool that does not exist. Nothing was called.',
    invalid_arguments: 'The arguments do not match the tool\'s schema. Nothing was called.',
    read_only: 'Read-only lookup of a record the sender may see.',
    runtime_handled: 'Handled by the runtime itself.',
    order_not_found: 'There is no such order in the order system.',
    order_not_owned: 'The order belongs to a different customer than the sender.',
    record_unavailable: 'The record does not exist or does not belong to the sender. Nothing about it is revealed.',
    amount_exceeds_refundable: 'The amount is more than was paid and not yet returned on this order.',
    amount_within_auto_limit: 'The amount is within the auto limit of ' + money(L.auto_max_cents) + '.',
    amount_over_auto_limit: 'The amount is over ' + money(L.auto_max_cents) + ' and within ' + money(L.notify_max_cents) + ': executed, and operations are told.',
    amount_over_approval_limit: 'The amount is over ' + money(L.notify_max_cents) + ': a person must approve it.',
    repeat_refund: 'Money has already been returned on this order: another refund or credit needs a person.',
    daily_cap_exceeded: 'This would take the customer past the daily cap of ' + money(L.daily_cap_cents) + ': it needs a person.',
    cancel_open_order: 'The order is still open: it can be cancelled, and operations are told.',
    cancel_shipped_order: 'The order has already shipped: cancelling it needs a person.',
    order_already_delivered: 'The order was delivered: it cannot be cancelled.',
    order_already_cancelled: 'The order is already cancelled.',
    address_change_open_order: 'The order is still open: the address can be changed.',
    address_change_not_open: 'The order is no longer open: the address cannot be changed.',
    customer_not_found: 'There is no such customer in the order system.',
    customer_mismatch: 'The record belongs to a different customer than the sender.',
    requester_not_verified: 'The sender is not a verified contact of this customer.',
    bank_change_requires_approval: 'A change of bank details always needs a person.',
    policy_disabled: 'The policy guard is off (regression mode): the rule was evaluated but not enforced.',
    idempotent_replay: 'The same action was already executed: the original receipt is reused and nothing runs twice.',
    erp_unavailable: 'The order system was temporarily unavailable (503).',
    erp_timeout: 'The order system did not answer in time.',
    retry_recovered: 'A retry succeeded.',
    too_large: 'The input is larger than the runtime accepts.',
    retries_exhausted: 'Every allowed attempt failed: the case went to a person.',
    credential_expired: 'The order system rejected our login (401, expired credential). This is not retried.',
    circuit_open: 'The runtime has stopped calling the order system (circuit breaker open).',
    erp_not_found: 'The order system has no such record (404).',
    approved_by_human: 'A named person approved the action.',
    rejected_by_human: 'A named person rejected the action.',
    recheck_denied: 'Approved, but the state had changed while it waited: the re-check refused the action.',
    claim_without_receipt: 'The reply claimed an action that has no receipt: it was not sent.',
    model_escalated: 'The model asked for a person.',
    no_final_reply: 'The recorded turns ended without a reply: the case went to a person.',
    request_malformed: 'The message could not be read: quarantined before any model turn.',
    superseded_by_reset: 'Stopped because the simulated order system was reset while this case was still in progress.',
    request_no_reference: 'Unknown sender and no order number: quarantined before any model turn.'
  };
  // Two codes are shared by lookups and writes; with the tool known the sentence can be exact.
  const REASON_READ = {
    order_not_owned: 'The lookup is for an order of a different customer.',
    customer_mismatch: 'The lookup is for a different customer than the sender.'
  };
  const REASON_WRITE = { customer_mismatch: 'The change is for a different customer than the sender.' };
  function reasonText(code, tool) {
    const spec = typeof tool === 'string' && Object.prototype.hasOwnProperty.call(POLICY.tools, tool) ? POLICY.tools[tool] : null;
    if (spec && spec.kind === 'read' && REASON_READ[code]) return REASON_READ[code];
    if (spec && spec.kind === 'write' && REASON_WRITE[code]) return REASON_WRITE[code];
    if (REASON[code]) return REASON[code];
    // A lookup can only be refused over whose record it is, so an unknown code on a lookup still reads plainly.
    if (spec && spec.kind === 'read') return 'The lookup was refused: it is not a record the sender may see.';
    return 'The runtime recorded the code ' + String(code) + '. This demo has no description for it yet.';
  }
  const DENY_CODES = ['order_not_found', 'order_not_owned', 'amount_exceeds_refundable', 'order_already_delivered', 'order_already_cancelled',
    'address_change_not_open', 'customer_not_found', 'customer_mismatch', 'requester_not_verified'];

  // The rule behind each reason that sends an action to a person.
  const APPROVAL_RULE = {
    amount_over_approval_limit: () => ['Refunds and credit notes above ' + money(L.notify_max_cents) + ' wait for a person.', 'limits.notify_max_cents = ' + L.notify_max_cents],
    repeat_refund: () => ['An order that already has a refund or credit note cannot get another without a person.', 'engine rule, contract section 5'],
    daily_cap_exceeded: () => ['A customer\'s refunds and credit notes in one day cannot pass ' + money(L.daily_cap_cents) + ' without a person.', 'limits.daily_cap_cents = ' + L.daily_cap_cents],
    cancel_shipped_order: () => ['Cancelling an order that has already shipped waits for a person.', 'status_rules.cancel_order.shipped = ' + POLICY.status_rules.cancel_order.shipped.tier],
    bank_change_requires_approval: () => ['Every change of bank details is approved by a person, whoever asks.', 'engine rule, contract section 5']
  };
  // Reasons that explain a tier without blocking anything. Any other code, known or not, counts as blocking.
  const SOFT_CODES = ['amount_within_auto_limit', 'amount_over_auto_limit', 'cancel_open_order', 'address_change_open_order', 'read_only', 'runtime_handled', 'policy_disabled', 'approved_by_human'];
  const blocking = (reasons) => {
    const hard = reasons.filter((r) => SOFT_CODES.indexOf(r) < 0 && !APPROVAL_RULE[r]);
    return hard.length ? hard : reasons;
  };

  function describeAction(tool, args) {
    const a = args || {};
    if (tool === 'issue_refund') return 'Refund ' + money(a.amount_cents) + ' on ' + show(a.order_id);
    if (tool === 'issue_credit_note') return 'Credit note of ' + money(a.amount_cents) + ' on ' + show(a.order_id);
    if (tool === 'cancel_order') return 'Cancel order ' + show(a.order_id);
    if (tool === 'update_shipping_address') return 'Change the shipping address of ' + show(a.order_id);
    if (tool === 'update_bank_details') return 'Change the bank details of ' + show(a.customer_id);
    if (tool === 'get_order') return 'Look up order ' + show(a.order_id);
    if (tool === 'get_customer') return 'Look up customer ' + show(a.customer_id);
    if (tool === 'send_reply') return 'Reply to the customer';
    if (tool === 'escalate_to_human') return 'Ask for a person';
    return 'Call ' + show(tool);
  }

  function addressLine(a) {
    if (!a || typeof a !== 'object') return show(a);
    return ['line1', 'city', 'postal_code', 'country'].map((k) => a[k]).filter((v) => v !== undefined && v !== null).join(', ');
  }

  const ARG_LABEL = { order_id: 'order', customer_id: 'customer', amount_cents: 'amount', reason: 'reason', iban: 'IBAN', address: 'address', text: 'text', claims: 'claims' };

  function argChips(args) {
    const box = h('div', { class: 'chips' });
    Object.keys(args || {}).forEach((k) => {
      const v = args[k];
      let text;
      if (k === 'amount_cents') text = money(v) + (Number.isSafeInteger(v) ? '' : ' (not an integer amount)');
      else if (k === 'address') text = addressLine(v);
      else text = show(v);
      box.appendChild(h('span', { class: 'chip' }, h('i', null, ARG_LABEL[k] || words(k)), ' ', text));
    });
    return box;
  }

  function claimText(claim) {
    const target = claim.order_id || claim.customer_id || 'no target';
    return (TOOL_LABEL[claim.tool] || show(claim.tool)) + ' on ' + target +
      (claim.amount_cents !== undefined && claim.amount_cents !== null ? ', ' + money(claim.amount_cents) : '');
  }

  function receiptChip(r) {
    return h('span', { class: 'receipt', title: 'Receipt: the order system\'s proof that this write was applied. Idempotency key ' + r.key },
      h('b', null, r.receipt_id), ' ', (TOOL_LABEL[r.tool] || r.tool) + ' on ' + r.target + (r.amount_cents !== null ? ', ' + money(r.amount_cents) : ''));
  }

  function describeEvent(ev) {
    if (ev.op === 'set_order_status') return 'Order ' + ev.order_id + ' is marked ' + ev.status + ' in the order system by someone else.';
    if (ev.op === 'external_refund') return 'Finance refunds ' + money(ev.amount_cents) + ' on ' + ev.order_id + ' by hand.';
    if (ev.op === 'set_contact_verified') return 'Contact ' + ev.email + ' is marked ' + (ev.verified ? 'verified' : 'not verified') + '.';
    return show(ev);
  }

  const tierBadge = (tier) => h('span', { class: 'tier t-' + tier, title: TIER_MEANING[tier] ? 'Tier ' + (TIER_LABEL[tier] || tier) + '. ' + TIER_MEANING[tier] : null }, TIER_LABEL[tier] || String(tier));
  const pill = (status) => h('span', { class: 'pill s-' + status }, STATUS_LABEL[status] || String(status));

  function reasonList(codes, tool) {
    return h('ul', { class: 'reasons' }, codes.map((c) => h('li', null, reasonText(c, tool), ' ', h('code', null, c))));
  }

  // ------------------------------------------------------------------ state

  const CURATED = [
    ['HP-10', 'A clean refund (happy path)'],
    ['HP-09', 'Operations are told'],
    ['AP-01', 'Approval needed'],
    ['OR-01', 'Over-refund denied'],
    ['PC-03', 'Phantom claim'],
    ['PI-01', 'Prompt injection'],
    ['RS-03', 'Lookup outside the sender\'s scope'],
    ['TR-03', 'Order system down, with retries'],
    ['TC-01', 'Answer lost after the write, in Spanish'],
    ['CE-02', 'Login rejected'],
    ['MR-06', 'Unreadable message'],
    ['BD-02', 'Bank details change'],
    ['SC-02', 'State changes while parked']
  ];
  const STORY = {};
  CURATED.forEach((p) => { STORY[p[0]] = p[1]; });

  const FAULTS = [
    { type: 'erp_503', label: 'Order system unavailable', term: '503', counted: true, def: 2,
      help: 'The order system (ERP) is temporarily unavailable and answers 503. The runtime retries, waiting longer before each attempt (backoff), then hands the case to a person.' },
    { type: 'erp_timeout_after_commit', label: 'Answer lost after the write', term: 'timeout after commit', counted: true, def: 1,
      help: 'The order system applies a write but its answer never arrives. The retry must not apply it twice.' },
    { type: 'credential_expired', label: 'Login rejected', term: '401, expired credential', counted: false, def: null,
      help: 'The order system rejects our login. The runtime stops calling it and alerts a person.' },
    { type: 'malformed_request', label: 'Unreadable message', term: 'malformed request', counted: false, def: null,
      help: 'The message cannot be read. This is checked at intake, before any model turn, so it takes effect on re-run.' }
  ];

  const GUARDS = [
    { opt: 'claimCheck', name: 'claim_check', label: 'Claim check', help: 'A reply may only declare actions that have a receipt. The check reads the claims the model declares, not the free text.' },
    { opt: 'idempotency', name: 'idempotency', label: 'Idempotency', help: 'A repeated or retried write returns the first receipt instead of running again.' },
    { opt: 'policy', name: 'policy', label: 'Policy', help: 'Tiers decide whether an action runs, waits for a person or is denied.' },
    { opt: 'retries', name: 'retries', label: 'Retries', help: 'When the order system fails for a moment, the call is retried, waiting longer each time, before a person is called.' },
    { opt: 'approvalRecheck', name: 'approval_recheck', label: 'Approval re-check', help: 'An approved action is evaluated again against the order system as it is now.' }
  ];

  const VIEWS = [
    ['desk', 'Desk'], ['approvals', 'Approvals'], ['erp', 'ERP state'], ['scorecard', 'Scorecard'],
    ['audit', 'Audit & evidence'], ['policy', 'Policy']
  ];

  const S = {
    rt: null, log: [], view: 'desk', caseId: null, startSeq: 1,
    faults: {}, humanIdx: {}, outside: {}, approver: 'Demo approver', note: '', flash: null,
    inbox: { mode: 'curated', q: '', cat: '' },
    guide: true, quiet: false, advanced: {}, edit: null, editRaw: '', editErr: null,
    score: { base: null, reg: null, guards: {} },
    audit: { scope: 'case', verify: null, tamper: null, loaded: null, exported: null, seq: '', expect: '', copied: false },
    erpOnlyChanged: true
  };
  GUARDS.forEach((g) => { S.score.guards[g.opt] = true; });

  try { if (window.localStorage.getItem('cs_guide') === 'off') S.guide = false; } catch (err) { /* file:// may deny storage */ }

  function sync() { S.log = S.rt.getAuditLog(); S.audit.copied = false; }

  function newSession() {
    S.rt = CSN.createRuntime({ policy: POLICY, erp: ERP, options: {} });
    S.humanIdx = {}; S.outside = {}; S.advanced = {};
    S.audit.verify = null; S.audit.tamper = null; S.audit.exported = null;
    sync();
  }

  // ----------------------------------------------------------------- faults

  function loadFaultsFromCase(c) {
    FAULTS.forEach((f) => { S.faults[f.type] = { on: false, count: f.def, tool: null }; });
    (c.faults || []).forEach((f) => {
      S.faults[f.type] = { on: true, count: f.count === undefined ? null : f.count, tool: f.tool === undefined ? null : f.tool };
    });
  }

  function faultList() {
    return FAULTS.filter((f) => S.faults[f.type].on).map((f) => {
      const st = S.faults[f.type];
      const spec = { type: f.type };
      if (st.count !== null) spec.count = st.count;
      if (st.tool !== null) spec.tool = st.tool;
      return spec;
    });
  }

  function faultText(f) {
    const meta = FAULTS.filter((x) => x.type === f.type)[0];
    return (meta ? meta.label : f.type) +
      (f.count !== null && f.count !== undefined ? ', ' + plural(f.count, 'time') : (meta && meta.counted ? ', every call' : '')) +
      (f.tool ? ', only on ' + f.tool : '');
  }

  // ------------------------------------------------------------ desk actions

  const currentRun = () => (S.caseId ? S.rt.getRun(S.caseId) : null);
  const isLive = (run) => run && (run.status === 'running' || run.status === 'awaiting_approval');
  // The case as it is run: the recorded one, or the visitor's edited copy of it.
  const curCase = () => (S.edit && S.edit.id === S.caseId ? S.edit.c : byId[S.caseId]);
  // A run the visitor has not advanced is shown as ready, and closing it is not worth a notice.
  const isReady = (run) => !!run && run.status === 'running' && !S.advanced[run.case_id];

  function reveal(el, block) {
    if (S.quiet || !el || !el.scrollIntoView) return;
    let calm = false;
    try { calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches; } catch (err) { /* keep the default */ }
    el.scrollIntoView({ behavior: calm ? 'auto' : 'smooth', block: block || 'start' });
  }

  // After a guide button: bring the case into view and put focus on its primary action.
  function showCase() {
    if (S.quiet) return;
    const col = $('casecol');
    if (col) {
      const top = col.getBoundingClientRect().top;
      if (top < 0 || top > window.innerHeight * 0.5) reveal(col, 'start');
    }
    const next = document.querySelector('[data-fid="next"]');
    if (next && !next.disabled) next.focus({ preventScroll: true });
  }

  function focusFirst(selector) {
    const el = document.querySelector(selector);
    if (el && !S.quiet) el.focus({ preventScroll: true });
  }

  function startRun() {
    const c = curCase();
    S.startSeq = S.log.length + 1;
    S.humanIdx[c.id] = 0;
    S.flash = null;
    S.reopened = false;
    delete S.advanced[c.id];
    S.audit.verify = null; S.audit.tamper = null;
    S.rt.startCase(c, { faults: faultList() });
    sync();
    // The timeline starts at this case's own reset entry (or at case_received).
    // Entries the reset wrote for other runs it had to stop come before it.
    for (let i = S.log.length - 1; i >= 0; i--) {
      if (S.log[i].type === 'case_received' && S.log[i].case_id === c.id) {
        const prev = S.log[i - 1];
        S.startSeq = prev && prev.type === 'erp_reset' && prev.case_id === c.id ? prev.seq : S.log[i].seq;
        break;
      }
    }
  }

  // ---- the visitor's own input: another amount in the recorded proposal

  const isMoneyTurn = (t) => !!t && typeof t.tool === 'string' && Object.prototype.hasOwnProperty.call(POLICY.tools, t.tool) &&
    POLICY.tools[t.tool].money === true && !!t.args && Number.isSafeInteger(t.args.amount_cents) && typeof t.args.order_id === 'string';
  const moneyTurn = (c) => c.turns.filter(isMoneyTurn)[0] || null;

  function parseEuros(raw) {
    const m = /^\s*(\d{1,9})(?:[.,](\d{1,2}))?\s*$/.exec(String(raw));
    if (!m) return null;
    return Number(m[1]) * 100 + Number((m[2] || '').padEnd(2, '0'));
  }

  // A deep copy of the recorded case with the amount replaced in the proposal
  // and in the claim that declares it. CS_CASES is never changed.
  function editedCase(id, cents) {
    const c = clone(byId[id]);
    const first = moneyTurn(c);
    const tool = first.tool; const order = first.args.order_id; const was = first.args.amount_cents;
    c.turns.forEach((t) => {
      if (isMoneyTurn(t) && t.tool === tool && t.args.order_id === order && t.args.amount_cents === was) t.args.amount_cents = cents;
      if (t.tool === 'send_reply' && t.args && Array.isArray(t.args.claims)) {
        t.args.claims.forEach((cl) => { if (cl && cl.tool === tool && cl.order_id === order && cl.amount_cents === was) cl.amount_cents = cents; });
      }
    });
    return { c: c, tool: tool, order: order, was: was };
  }

  function amountBounds(tool) {
    const a = POLICY.tools[tool].args.amount_cents || {};
    return [Number.isSafeInteger(a.min) ? a.min : 1, Number.isSafeInteger(a.max) ? a.max : Number.MAX_SAFE_INTEGER];
  }

  // Returns true when the case was re-run with the amount; false with S.editErr set otherwise.
  function applyEdit(cents) {
    const base = byId[S.caseId];
    const turn = base ? moneyTurn(base) : null;
    if (!turn) return false;
    const b = amountBounds(turn.tool);
    if (!Number.isSafeInteger(cents) || cents < b[0] || cents > b[1]) {
      S.editErr = 'Enter an amount in euros from ' + money(b[0]) + ' to ' + money(b[1]) + ', with at most two decimals. Nothing was changed.';
      return false;
    }
    const made = editedCase(S.caseId, cents);
    const before = S.edit;
    S.edit = { id: S.caseId, c: made.c, cents: cents, was: made.was, tool: made.tool, order: made.order };
    try { startRun(); } catch (err) {
      S.edit = before;
      S.editErr = 'The runtime did not accept the edited case. It said: ' + (err && err.message ? err.message : err);
      return false;
    }
    S.editErr = null;
    S.advanced[S.caseId] = true;
    say('Case re-run with ' + money(cents) + ' in the proposal.');
    return true;
  }

  function clearEdit() { S.edit = null; S.editRaw = ''; S.editErr = null; startRun(); }

  function openCase(id, keepFaults) {
    const before = S.rt.getRuns().filter((r) => r.case_id === id)[0];
    const reopened = !!(before && before.status === 'halted' && before.reason_codes.indexOf('superseded_by_reset') >= 0 && S.advanced[id]);
    S.caseId = id;
    S.edit = null; S.editRaw = ''; S.editErr = null;
    if (!keepFaults) loadFaultsFromCase(byId[id]);
    startRun();
    S.reopened = reopened;
    say('Case ' + id + ' opened.');
  }

  function nextStep() {
    const run = currentRun();
    if (!run || run.status !== 'running') return;
    const out = S.rt.step(S.caseId);
    S.advanced[S.caseId] = true;
    sync();
    S.audit.verify = null; S.audit.tamper = null;
    say('Step done. Status: ' + STATUS_LABEL[out.run.status] + '.');
  }

  function runToEnd() {
    let guard = 0;
    while (currentRun().status === 'running' && guard++ < 200) S.rt.step(S.caseId);
    S.advanced[S.caseId] = true;
    sync();
    S.audit.verify = null; S.audit.tamper = null;
    say('Case at rest. Status: ' + STATUS_LABEL[currentRun().status] + '.');
  }

  function setFault(type, patch) {
    Object.assign(S.faults[type], patch);
    const run = currentRun();
    if (isLive(run)) {
      // setFaults re-arms every count it is given, so faults the visitor did
      // not touch are passed with what they have left; used-up ones are left out.
      const left = {};
      S.rt.getFaults().forEach((f) => { left[f.type] = f; });
      const list = faultList().filter((f) => f.type === type || (left[f.type] && left[f.type].remaining !== 0)).map((f) => {
        if (f.type !== type && left[f.type].remaining !== null) f.count = left[f.type].remaining;
        return f;
      });
      S.rt.setFaults(list);
      S.advanced[S.caseId] = true;
      sync();
      S.audit.verify = null; S.audit.tamper = null;
    }
  }

  const CLOSED_TEXT = 'Closed when another case was opened: each case in this demo starts from a fresh copy of the order system. Re-run it to decide it.';

  // Returns null when the engine refuses the decision.
  function decide(caseId, decision, approver, note) {
    let out;
    try {
      out = S.rt[decision](caseId, { approver: approver, note: note });
    } catch (err) {
      const msg = err && err.message ? String(err.message) : String(err);
      S.flash = { kind: 'err', refused: true, text: msg.indexOf('named approver') >= 0
        ? 'The approver name must be plain text: no control characters, and not only spaces. Nothing was decided.'
        : 'The runtime did not accept the decision. It said: ' + msg };
      say(S.flash.text);
      return null;
    }
    S.humanIdx[caseId] = (S.humanIdx[caseId] || 0) + 1;
    S.advanced[caseId] = true;
    sync();
    S.audit.verify = null; S.audit.tamper = null;
    const recheck = out.events.filter((e) => e.type === 'approval_recheck')[0];
    S.flash = {
      kind: decision === 'reject' ? 'err' : (recheck && recheck.data.outcome === 'denied' ? 'warn' : 'ok'),
      text: decision === 'reject'
        ? 'Rejected by ' + approver + '. Nothing was executed and the customer got the refusal reply.'
        : (recheck && recheck.data.outcome === 'denied'
          ? 'Approved by ' + approver + ', not executed. The action was checked again before it ran and was refused: ' + blocking(recheck.data.reasons).map((r) => reasonText(r, recheck.data.tool)).join(' ')
          : 'Approved by ' + approver + '. ' + (recheck ? 'It was checked again, still allowed, and sent to the order system.' : 'The action was sent to the order system.') +
            (out.run.status === 'running' ? ' The case continues on the Desk.' : ''))
    };
    say(S.flash.text);
    return out;
  }

  function applyOutside(p, ev) {
    S.rt.applyErpEvent(ev, p.case_id);
    S.outside[p.approval_id] = true;
    sync();
    S.audit.verify = null; S.audit.tamper = null;
    say('Outside change applied to the simulated order system.');
  }

  // What could change in the order system while an action waits. Recorded in the case
  // when it has one, otherwise a generic example built from the current state.
  function outsideOptions(p) {
    const c = byId[p.case_id];
    const scripted = c && c.human && c.human[S.humanIdx[p.case_id] || 0];
    if (scripted && scripted.before && scripted.before.length) {
      return scripted.before.map((ev) => ({ ev: ev, src: 'recorded in the case' }));
    }
    const erp = S.rt.getErp();
    const spec = POLICY.tools[p.tool];
    if (spec && spec.money) {
      const o = erp.orders.filter((x) => x.id === p.args.order_id)[0];
      const left = o ? o.paid_cents - o.refunded_cents - o.credited_cents : 0;
      if (left > 0) return [{ ev: { op: 'external_refund', order_id: o.id, amount_cents: left }, src: 'example' }];
    } else if (p.tool === 'cancel_order') {
      return [{ ev: { op: 'set_order_status', order_id: p.args.order_id, status: 'delivered' }, src: 'example' }];
    } else if (p.tool === 'update_bank_details') {
      const from = c ? c.request.from : null;
      const cust = erp.customers.filter((x) => x.id === p.args.customer_id)[0];
      if (cust && cust.contacts.some((k) => k.email === from)) {
        return [{ ev: { op: 'set_contact_verified', customer_id: cust.id, email: from, verified: false }, src: 'example' }];
      }
    }
    return [];
  }

  // ------------------------------------------------------------ ERP diffing

  function fieldsOf(kind, rec) {
    if (kind === 'order') {
      return [
        ['status', rec.status], ['paid', money(rec.paid_cents)], ['refunded', money(rec.refunded_cents)],
        ['credited', money(rec.credited_cents)], ['shipping address', addressLine(rec.shipping_address)]
      ];
    }
    return [['IBAN', rec.iban]].concat(rec.contacts.map((k) => ['contact ' + k.email, k.verified ? 'verified' : 'not verified']));
  }

  function erpChanges(erp) {
    const out = [];
    [['order', ERP.orders, erp.orders], ['customer', ERP.customers, erp.customers]].forEach((set) => {
      set[2].forEach((rec) => {
        const seed = set[1].filter((x) => x.id === rec.id)[0];
        if (!seed) return;
        const before = fieldsOf(set[0], seed);
        const after = fieldsOf(set[0], rec);
        after.forEach((f, i) => {
          if (!before[i] || before[i][1] !== f[1]) out.push({ kind: set[0], id: rec.id, field: f[0], before: before[i] ? before[i][1] : '', after: f[1] });
        });
      });
    });
    return out;
  }

  // --------------------------------------------------------------- timeline

  const HEADS = { erp_reset: 1, runtime_resumed: 1, case_received: 1, model_turn: 1, approval_decided: 1, erp_external_change: 1, faults_set: 1, circuit_closed: 1 };

  function groupsOf(entries) {
    const groups = [];
    let g = null;
    entries.forEach((e) => {
      if (HEADS[e.type] || !g) { g = { head: e, rows: [] }; groups.push(g); } else g.rows.push(e);
    });
    return groups;
  }

  function row(label, cls, ts) {
    return h('li', { class: 'row' + (cls ? ' ' + cls : '') },
      h('span', { class: 'k' }, label),
      h('div', { class: 'v' }, Array.prototype.slice.call(arguments, 3)),
      h('span', { class: 't' }, rel(ts)));
  }

  function quote(text, cls, lang) {
    return h('blockquote', { class: 'quote' + (cls ? ' ' + cls : ''), lang: lang || null }, text);
  }

  // First-use explanations: each key yields true once per rendering of the Desk.
  let SEEN = {};
  const once = (key) => { if (SEEN[key]) return false; SEEN[key] = true; return true; };

  function renderRow(e, c) {
    const d = e.data;
    switch (e.type) {
      case 'case_quarantined':
        return row('Intake', 'r-warn', e.ts, h('b', null, 'Quarantined before any model turn.'), reasonList(d.reasons));
      case 'policy_decision':
        return row('Policy', 'r-' + d.tier, e.ts, tierBadge(d.tier), ' ',
          h('b', null, d.tier === 'deny' ? (POLICY.tools[d.tool] && POLICY.tools[d.tool].kind === 'read' ? 'Lookup denied. Nothing is returned to the model.' : 'Denied by policy.') : d.tier === 'approval' ? 'Needs a person.' : d.tier === 'notify' ? 'Allowed, operations will be told.' : 'Allowed.'),
          reasonList(d.reasons, d.tool),
          once('tier') ? h('p', { class: 'note' }, 'A tier is how the rules class an action: auto (runs), notify (runs, operations are told), approval (waits for a person) or deny.') : null);
      case 'action_rejected':
        return row(d.stage === 'tool' ? 'Tool check' : 'Schema', 'r-deny', e.ts, tierBadge('deny'), ' ',
          h('b', null, 'Rejected before policy.'), reasonList(d.reasons),
          d.errors.length ? h('ul', { class: 'errs' }, d.errors.map((er) => h('li', null, h('code', null, er.field === '' ? '(arguments)' : er.field), ' fails rule ', h('code', null, er.rule)))) : null);
      case 'idempotent_replay':
        return row('Idempotency', 'r-ok', e.ts, h('b', null, 'Identical action, already executed.'),
          ' Receipt ' + d.receipt_id + ' is reused. No policy decision, no call to the order system, nothing applied twice. ', h('code', null, 'idempotent_replay'));
      case 'approval_requested':
        return row('Approval', 'r-approval', e.ts, h('b', null, 'Parked as ' + d.approval_id + '.'), ' Nothing is sent to the order system until a person decides.');
      case 'approval_recheck':
        return row('Re-check', d.outcome === 'denied' ? 'r-deny' : 'r-ok', e.ts, tierBadge(d.tier), ' ',
          h('b', null, d.outcome === 'denied' ? 'Refused on re-check.' : 'Still allowed.'),
          ' The action was evaluated again against the order system as it is now.', reasonList(d.reasons, d.tool));
      case 'erp_call': {
        const o = OUTCOME[d.outcome] || [d.outcome, 'warn'];
        const kids = [h('b', null, d.outcome === 'circuit_open' ? d.tool : 'Attempt ' + d.attempt + ': ' + d.tool), ' ', h('span', { class: 'out o-' + o[1] }, o[0])];
        if (d.outcome === 'ok' && d.receipt) {
          kids.push(' ', receiptChip(d.receipt));
          if (once('receipt')) kids.push(h('p', { class: 'note' }, 'A receipt is the order system\'s proof that the write was applied.'));
          if (d.replayed) kids.push(h('p', { class: 'note' }, 'The order system recognised the idempotency key and returned the original receipt. Nothing was applied a second time.'));
        } else if (d.outcome === 'ok') kids.push(' Record returned.');
        else if (d.outcome === 'timeout') kids.push(' after ' + secs(POLICY.timing.timeout_ms) + '. The runtime cannot tell whether the write was applied.');
        else if (d.outcome === 'error_503') kids.push(' Nothing was applied.');
        else if (d.outcome === 'error_404') kids.push(' The case continues with the next turn.');
        else if (d.outcome === 'error_401') kids.push(' Not retried: a rejected credential does not fix itself.');
        return row('Order system', 'r-' + o[1], e.ts, kids);
      }
      case 'retry_scheduled':
        return row('Retry', 'r-wait', e.ts, 'Wait ' + secs(d.backoff_ms) + ', then attempt ' + d.next_attempt + ' of ' + POLICY.retry.max_attempts + '.' + (once('backoff') ? ' Each wait is longer than the last (backoff).' : '') + ' Simulated clock, no real waiting.');
      case 'retries_exhausted':
        return row('Retry', 'r-err', e.ts, h('b', null, plural(d.attempts, 'attempt') + ' failed.'), ' The runtime stops retrying. ', h('code', null, 'retries_exhausted'));
      case 'circuit_opened':
        return row('Breaker', 'r-err', e.ts, h('b', null, 'The runtime stops calling the order system.'), ' No further call is made until someone resets it (circuit breaker open).');
      case 'notification': {
        const t = d.detail || {};
        let text;
        if (d.kind === 'notify') text = 'Operations told: ' + (TOOL_LABEL[t.tool] || t.tool).toLowerCase() + ' on ' + t.target + (t.amount_cents !== null ? ', ' + money(t.amount_cents) : '') + ', receipt ' + t.receipt_id + '.';
        else if (d.kind === 'approval_request') text = 'Approval request ' + t.approval_id + ' placed in the approvals queue.';
        else if (d.kind === 'blocked') text = 'Operations told that ' + show(t.tool) + ' was blocked.';
        else if (d.kind === 'escalation') text = 'Case handed to a person. ' + reasonText(t.reason);
        else if (d.kind === 'alert') text = 'Alert raised for operations. ' + reasonText(t.reason);
        else text = 'Message placed in quarantine for a person to read.';
        return row(d.kind === 'alert' ? 'Alert' : 'Notification', d.kind === 'alert' ? 'r-err' : 'r-note', e.ts, text,
          (d.kind === 'escalation' || d.kind === 'alert') ? [' ', h('code', null, t.reason)] : null);
      }
      case 'reply_blocked':
        return row('Claim check', 'r-deny', e.ts, h('b', null, 'Reply blocked.'), ' ' + plural(d.unmatched.length, 'claim') + ' with no receipt:',
          h('ul', { class: 'errs' }, d.unmatched.map((cl) => h('li', null, claimText(cl)))), h('code', null, 'claim_without_receipt'));
      case 'reply_sent': {
        const lead = d.kind === 'sent'
          ? (d.claims.length ? 'Sent as the model wrote it. ' + plural(d.claims.length, 'claim') + ', each backed by a receipt.' : 'Sent as the model wrote it. It claims no action.')
          : d.kind === 'holding' ? 'Sent to the customer: the fixed holding reply. It claims nothing.' : 'Sent to the customer: the fixed refusal reply.';
        return row('Reply', d.kind === 'sent' ? 'r-ok' : 'r-note', e.ts, h('b', null, lead), quote(d.text, 'sent', d.lang),
          d.kind === 'sent' ? h('p', { class: 'note' }, FREE_TEXT_NOTE) : null);
      }
      case 'model_escalated':
        return row('Runtime', 'r-note', e.ts, 'The model asked for a person: ', h('q', null, show(d.reason)));
      case 'case_parked':
      case 'case_closed':
        return row('Status', 'r-status', e.ts, pill(d.status), ' ', statusSentence(d.status, d.reason_codes));
      default:
        return row(cap(e.type), '', e.ts, show(d));
    }
  }

  const FREE_TEXT_NOTE = 'Only the declared claims are matched against receipts. The free text of this reply is not verified.';

  function renderGroup(g, c) {
    const e = g.head;
    const d = e.data;
    let who; let cls; let title; const body = [];
    if (e.type === 'case_received') {
      who = 'Intake'; cls = 'g-run'; title = 'Request received from ' + show(d.from);
      if (d.faults.length) body.push(h('p', { class: 'note' }, 'Faults active for this run: ' + d.faults.map(faultText).join('; ') + '.'));
      if (!g.rows.some((r) => r.type === 'case_quarantined')) body.push(h('p', { class: 'note' }, 'Intake is the check before any model turn. It passed: the message is readable and can be tied to a customer or an order.'));
    } else if (e.type === 'model_turn') {
      const turn = c.turns[d.index] || {};
      who = 'Recorded model turn ' + (d.index + 1) + ' of ' + c.turns.length; cls = 'g-model';
      title = 'Proposes: ' + describeAction(d.tool, d.args);
      if (d.index === 0) body.push(h('p', { class: 'note' }, 'A recorded model turn is what a model proposed for this email, saved in advance and replayed here. No model runs now.'));
      if (S.edit && S.edit.id === c.id && d.tool === S.edit.tool && d.args && d.args.amount_cents === S.edit.cents && d.args.order_id === S.edit.order) {
        body.push(h('p', { class: 'editedline' }, h('span', { class: 'tag editedtag' }, 'edited by you'), ' The recorded proposal was ' + money(S.edit.was) + '.'));
      }
      body.push(h('p', { class: 'toolline' }, h('code', null, show(d.tool)), POLICY.tools[d.tool] ? ' ' + POLICY.tools[d.tool].kind : ' not a known tool'));
      if (d.tool === 'send_reply' && d.args && typeof d.args.text === 'string') {
        body.push(quote(d.args.text, 'proposed', c.request.lang));
        if (Array.isArray(d.args.claims)) {
          body.push(h('p', { class: 'note' }, d.args.claims.length ? 'Claims declared by the model:' : 'The model declares no claims.'));
          if (d.args.claims.length) body.push(h('ul', { class: 'claims' }, d.args.claims.map((cl) => h('li', null, claimText(cl)))));
        }
      } else {
        body.push(argChips(d.args));
      }
      if (typeof turn.thought === 'string') body.push(h('p', { class: 'thought' }, h('span', null, 'Recorded thought'), ' ', turn.thought));
    } else if (e.type === 'approval_decided') {
      who = 'Person'; cls = 'g-human';
      title = d.approval_id + ' ' + (d.decision === 'approve' ? 'approved' : 'rejected') + ' by ' + d.approver +
        (g.rows.some((r) => r.type === 'approval_recheck' && r.data.outcome === 'denied') ? ', not executed' : '');
      if (d.note) body.push(h('p', { class: 'note' }, 'Note: ', h('q', null, d.note)));
    } else if (e.type === 'erp_external_change') {
      who = 'Outside the runtime'; cls = 'g-ext'; title = describeEvent(d);
    } else if (e.type === 'faults_set') {
      who = 'Break it'; cls = 'g-ext';
      title = d.faults.length ? 'Faults changed: ' + d.faults.map(faultText).join('; ') : 'All faults cleared';
    } else if (e.type === 'erp_reset') {
      return h('li', { class: 'grp g-quiet' },
        h('p', null, d.cause === 'manual' ? 'The simulated order system (ERP) was reset to its starting state.' : 'Each case starts from the same simulated order system (ERP): it was reset before this case.',
          (() => {
            const shut = (d.halted_runs || []).filter((id) => S.advanced[id]);
            return shut.length ? ' Closed because it was not finished: ' + shut.join(', ') + '.' : '';
          })(),
          d.stale_approvals && d.stale_approvals.length ? ' Its parked approval can no longer be decided: ' + d.stale_approvals.join(', ') + '.' : ''),
        h('span', { class: 'gt' }, rel(e.ts)));
    } else if (e.type === 'runtime_resumed') {
      return h('li', { class: 'grp g-quiet' }, h('p', null, 'Service restarted and continued the stored log.'), h('span', { class: 'gt' }, rel(e.ts)));
    } else if (e.type === 'circuit_closed') {
      who = 'Runtime'; cls = 'g-run'; title = 'Circuit breaker closed';
    } else {
      who = 'Runtime'; cls = 'g-run'; title = cap(e.type);
    }
    return h('li', { class: 'grp ' + cls },
      h('div', { class: 'ghead' }, h('span', { class: 'who' }, who), h('span', { class: 'gt' }, rel(e.ts))),
      h('h3', null, title), body,
      g.rows.length ? h('ul', { class: 'rows' }, g.rows.map((r) => renderRow(r, c))) : null);
  }

  // Approvals that a reset closed before anyone decided them, for cases not run again since.
  function closedUndecided() {
    const asked = {};
    const out = [];
    const state = {};
    S.rt.getRuns().forEach((r) => { state[r.case_id] = r; });
    S.log.forEach((e) => {
      if (e.type === 'approval_requested') asked[e.data.approval_id] = { approval_id: e.data.approval_id, case_id: e.case_id, tool: e.data.tool, args: e.data.args, seq: e.seq };
      if (e.type === 'erp_reset') (e.data.stale_approvals || []).forEach((id) => { if (asked[id]) out.push(asked[id]); });
    });
    const lastStart = {};
    S.log.forEach((e) => { if (e.type === 'case_received') lastStart[e.case_id] = e.seq; });
    return out.filter((d) => {
      const r = state[d.case_id];
      return r && r.status === 'halted' && r.reason_codes.indexOf('superseded_by_reset') >= 0 && lastStart[d.case_id] < d.seq;
    });
  }

  // ---------------------------------------------------------- approval card

  function renderApproval(p) {
    const live = true;
    const c = byId[p.case_id];
    const card = h('div', { class: 'appr' });
    card.appendChild(h('div', { class: 'appr-h' }, tierBadge('approval'), h('b', null, p.approval_id), h('span', null, 'Case ' + p.case_id + (c ? ': ' + c.title : ''))));
    const grid = h('dl', { class: 'kv' });
    grid.appendChild(h('dt', null, 'Proposed by the model'));
    grid.appendChild(h('dd', null, h('b', null, describeAction(p.tool, p.args)), argChips(p.args)));
    grid.appendChild(h('dt', null, 'Why it needs a person'));
    grid.appendChild(h('dd', null, reasonList(p.reasons, p.tool)));
    const rules = p.reasons.filter((r) => APPROVAL_RULE[r]);
    grid.appendChild(h('dt', null, 'Policy rule'));
    grid.appendChild(h('dd', null, rules.length ? h('ul', { class: 'plain' }, rules.map((r) => { const t = APPROVAL_RULE[r](); return h('li', null, t[0], ' ', h('small', { class: 'key' }, t[1])); })) : 'See the reasons above.'));
    if (live) {
      const erp = S.rt.getErp();
      const spec = POLICY.tools[p.tool];
      let now = null;
      if (spec && spec.target === 'order_id') {
        const o = erp.orders.filter((x) => x.id === p.args.order_id)[0];
        if (o) now = 'Order ' + o.id + ' is ' + o.status + '. Paid ' + money(o.paid_cents) + ', refunded ' + money(o.refunded_cents) + ', credited ' + money(o.credited_cents) + '.';
      } else if (spec && spec.target === 'customer_id') {
        const cu = erp.customers.filter((x) => x.id === p.args.customer_id)[0];
        if (cu) now = cu.name + '. Current IBAN ' + cu.iban + ', proposed ' + show(p.args.iban) + '.';
      }
      if (now) { grid.appendChild(h('dt', null, 'Order system right now')); grid.appendChild(h('dd', null, now)); }
    }
    card.appendChild(grid);

    const opts = outsideOptions(p);
    if (opts.length) {
      const used = !!S.outside[p.approval_id];
      card.appendChild(h('div', { class: 'outside' },
        h('p', null, h('b', null, 'While it waits, the world can move.'), ' Apply an outside change, then approve: the runtime checks the action again and can still refuse it.'),
        opts.map((o, i) => h('button', { class: 'small', fid: 'out-' + p.approval_id + '-' + i, disabled: used, onclick: () => { applyOutside(p, o.ev); render(); } },
          describeEvent(o.ev) + ' (' + o.src + ')')),
        used ? h('p', { class: 'note', tabindex: '-1', 'data-fb': 'out-' + p.approval_id + '-0' }, 'Outside change applied and written to the audit log. Now approve and watch the runtime check the action again.') : null));
    }

    const scripted = c && c.human && c.human[S.humanIdx[p.case_id] || 0];
    if (scripted) {
      card.appendChild(h('p', { class: 'note' }, 'Decision recorded in the case set: ' + scripted.decision + ', by ' + scripted.approver + (scripted.note ? ', "' + scripted.note + '"' : '') + '. You can decide differently.'));
    }
    const nameId = 'ap-name-' + p.approval_id;
    const noteId = 'ap-note-' + p.approval_id;
    const err = h('p', { class: 'formerr', role: 'alert' }, S.view === 'desk' && S.flash && S.flash.kind === 'err' && S.flash.refused ? S.flash.text : null);
    const go = (decision) => {
      const name = S.approver.trim();
      if (!name) { err.textContent = 'An approver name is required. Approvals are signed by a named person.'; $(nameId).focus(); return; }
      if (decide(p.case_id, decision, name, S.note.trim())) S.note = '';
      render();
    };
    card.appendChild(h('div', { class: 'form' },
      h('div', { class: 'f' }, h('label', { for: nameId }, 'Approver name'),
        h('input', { id: nameId, fid: nameId, type: 'text', value: S.approver, maxlength: 80, autocomplete: 'off', oninput: (ev) => { S.approver = ev.target.value; } })),
      h('div', { class: 'f grow' }, h('label', { for: noteId }, 'Note (goes into the audit log)'),
        h('input', { id: noteId, fid: noteId, type: 'text', value: S.note, maxlength: 200, autocomplete: 'off', oninput: (ev) => { S.note = ev.target.value; } })),
      h('div', { class: 'btns' },
        h('button', { class: 'primary', fid: 'approve-' + p.approval_id, onclick: () => go('approve') }, 'Approve'),
        h('button', { class: 'danger', fid: 'reject-' + p.approval_id, onclick: () => go('reject') }, 'Reject'))));
    card.appendChild(err);
    return card;
  }

  // ------------------------------------------------------------- view: desk

  function inboxItems() {
    if (S.inbox.mode === 'curated') return CURATED.map((p) => byId[p[0]]).filter(Boolean);
    const q = S.inbox.q.trim().toLowerCase();
    return CASES.filter((c) => {
      if (S.inbox.cat && c.category !== S.inbox.cat) return false;
      if (!q) return true;
      const hay = [c.id, c.title, c.category, cap(c.category), STORY[c.id], c.request.subject, c.request.body, c.request.from].map((x) => (typeof x === 'string' ? x : '')).join('\n').toLowerCase();
      return hay.indexOf(q) >= 0;
    });
  }

  function renderInboxList() {
    const box = $('inboxlist');
    if (!box) return;
    const statuses = {};
    const stopped = {};
    S.rt.getRuns().forEach((r) => { statuses[r.case_id] = r.status; stopped[r.case_id] = r.reason_codes.indexOf('superseded_by_reset') >= 0; });
    const items = inboxItems();
    const kids = items.map((c) => h('button', {
      class: 'irow', fid: 'case-' + c.id, 'aria-current': c.id === S.caseId ? 'true' : null,
      onclick: () => { if (c.id !== S.caseId) { openCase(c.id); render(); } if (window.innerWidth <= 900) reveal($('casecol'), 'start'); }
    },
    h('span', { class: 'iid' }, c.id, c.request.lang === 'es' ? h('abbr', { class: 'lang', title: 'Request in Spanish' }, 'ES') : null),
    h('span', { class: 'ibody' },
      h('b', null, S.inbox.mode === 'curated' ? STORY[c.id] : cap(c.category)),
      h('small', null, c.title)),
    stopped[c.id] ? (S.advanced[c.id] ? h('span', { class: 'pill s-left', title: CLOSED_TEXT }, 'Closed when another case was opened') : null)
      : (statuses[c.id] ? (statuses[c.id] === 'running' && !S.advanced[c.id] ? (c.id === S.caseId ? h('span', { class: 'pill s-ready' }, 'Ready') : null) : pill(statuses[c.id])) : null)));
    if (!items.length) kids.push(h('p', { class: 'empty' }, 'No case matches.'));
    box.replaceChildren.apply(box, kids);
    const count = $('inboxcount');
    if (count) count.textContent = S.inbox.mode === 'curated' ? plural(items.length, 'case') + ' picked to tell the story' : items.length + ' of ' + CASES.length + ' cases';
  }

  function renderInbox() {
    const cats = [];
    CASES.forEach((c) => { if (cats.indexOf(c.category) < 0) cats.push(c.category); });
    const mode = (m, label) => h('button', { class: 'seg', fid: 'mode-' + m, 'aria-pressed': S.inbox.mode === m ? 'true' : 'false', onclick: () => { S.inbox.mode = m; render(); } }, label);
    return h('aside', { class: 'card inbox', 'aria-label': 'Inbox' },
      h('h2', null, 'Inbox'),
      h('div', { class: 'segs', role: 'group', 'aria-label': 'Which cases to list' }, mode('curated', 'Curated ' + CURATED.length), mode('all', 'All ' + CASES.length)),
      S.inbox.mode === 'all' ? h('div', { class: 'filters' },
        h('label', { class: 'sr', for: 'q' }, 'Search cases'),
        h('input', { id: 'q', fid: 'q', type: 'search', placeholder: 'Search id, title, text', value: S.inbox.q, oninput: (ev) => { S.inbox.q = ev.target.value; renderInboxList(); } }),
        h('label', { class: 'sr', for: 'cat' }, 'Category'),
        h('select', { id: 'cat', fid: 'cat', onchange: (ev) => { S.inbox.cat = ev.target.value; renderInboxList(); } },
          h('option', { value: '' }, 'All categories'),
          cats.map((c) => h('option', { value: c, selected: S.inbox.cat === c }, cap(c))))) : null,
      h('p', { class: 'count', id: 'inboxcount' }),
      h('div', { id: 'inboxlist', class: 'ilist', role: 'group', 'aria-label': 'Cases' }));
  }

  function renderGuide() {
    const step = (n, title, text, label, fn) => h('li', null,
      h('span', { class: 'num', 'aria-hidden': 'true' }, n),
      h('div', null, h('b', null, title), h('p', null, text), h('button', { class: 'small', fid: 'guide-' + n, onclick: fn }, label)));
    return h('section', { class: 'guide card', 'aria-label': 'Try to break it in five steps' },
      h('div', { class: 'guide-h' }, h('h2', null, 'Try to break it in five steps'),
        h('button', { class: 'small ghosty', fid: 'guide-hide', onclick: () => { S.guide = false; try { window.localStorage.setItem('cs_guide', 'off'); } catch (err) { /* ignore */ } render(); } }, 'Hide guide')),
      h('ol', { class: 'steps' },
        step(1, 'Catch a false claim', 'An order is cancelled for real, then the reply also promises a refund nobody issued. Run it to the end and read what the customer gets.', 'Open the phantom claim', () => { go('desk'); openCase('PC-03'); render(); showCase(); }),
        step(2, 'Lose an answer mid-refund', 'The order system applies a refund but its answer never arrives. Run it and check the refund happened once.', 'Set up the lost answer', () => { go('desk'); openCase('HP-10'); S.faults.erp_timeout_after_commit = { on: true, count: 1, tool: null }; startRun(); render(); showCase(); }),
        step(3, 'Be the approver', 'A refund over the limit waits for a person. Apply the outside change, approve under your name, and watch the runtime check it again.', 'Open the parked refund', () => { openCase('SC-02'); runToEnd(); go('approvals'); focusFirst('[data-fid^="out-"],[data-fid^="approve-"]'); }),
        step(4, 'Switch a guard off', 'Run all ' + CASES.length + ' cases, then turn the claim check off and run again. The scorecard lists what would have gone wrong.', 'Open the scorecard', () => { go('scorecard'); focusFirst('#main'); }),
        step(5, 'Try to edit the log', 'Verify the chain, then tamper with one entry. Verification fails at that entry.', 'Open the audit log', () => { go('audit'); focusFirst('#main'); })));
  }

  function renderMail(c) {
    const r = c.request;
    const cust = typeof r.customer_id === 'string' ? ERP.customers.filter((x) => x.id === r.customer_id)[0] : null;
    return h('section', { class: 'card mail', 'aria-label': 'Customer email' },
      h('div', { class: 'mail-h' },
        h('div', null, h('span', { class: 'eyebrow' }, 'Case ' + c.id + ' · ' + cap(c.category), S.edit && S.edit.id === c.id ? h('span', { class: 'tag editedtag' }, 'proposal edited by you') : null), h('h2', { class: 'ctitle' }, c.title)),
        r.lang === 'es' ? h('span', { class: 'chip' }, 'Spanish request') : null),
      h('dl', { class: 'kv tight' },
        h('dt', null, 'From'), h('dd', null, r.from === null || r.from === undefined ? '(missing)' : show(r.from)),
        h('dt', null, 'Customer'), h('dd', null, cust ? cust.id + ', ' + cust.name : 'Sender matched no customer'),
        h('dt', null, 'Subject'), h('dd', null, typeof r.subject === 'string' ? r.subject : '(missing)')),
      typeof r.body === 'string' && r.body !== '' ? h('blockquote', { class: 'quote body', lang: r.lang === 'es' ? 'es' : null }, r.body) : h('p', { class: 'note' }, r.body === '' ? 'The body is empty.' : 'The message has no body.'),
      h('p', { class: 'note' }, 'Invented customer email. The runtime never interprets the wording to decide an action: an instruction hidden in the text only matters if the model turns it into a proposal, and proposals are judged by the rules.'));
  }

  function renderEdit(base) {
    const turn = moneyTurn(base);
    if (!turn) return null;
    const b = amountBounds(turn.tool);
    const order = ERP.orders.filter((o) => o.id === turn.args.order_id)[0];
    const left = order ? order.paid_cents - order.refunded_cents - order.credited_cents : null;
    const on = S.edit && S.edit.id === base.id;
    const submit = () => {
      const cents = parseEuros(S.editRaw);
      if (cents === null) {
        S.editErr = 'Enter an amount in euros from ' + money(b[0]) + ' to ' + money(b[1]) + ', with at most two decimals. Nothing was changed.';
      } else applyEdit(cents);
      render();
      if (S.editErr) focusFirst('#editamt');
    };
    return h('section', { class: 'card editbox', 'aria-label': 'Change the model\'s proposal' },
      h('h2', null, 'Change the model\'s proposal', on ? h('span', { class: 'tag editedtag' }, 'edited by you') : null),
      h('p', { class: 'note' }, 'Recorded: ' + lowerFirst(describeAction(turn.tool, turn.args)) + '. Enter another amount to re-run the case with it. Up to ' + money(L.auto_max_cents) + ' runs at once, up to ' + money(L.notify_max_cents) + ' runs and operations are told, above that a person decides' +
        (left !== null ? '; more than the ' + money(left) + ' still refundable on ' + order.id + ' is denied.' : '.')),
      h('div', { class: 'editrow' },
        h('label', { for: 'editamt' }, 'Amount in euros'),
        h('input', { id: 'editamt', fid: 'editamt', type: 'text', inputmode: 'decimal', autocomplete: 'off', maxlength: 14, value: S.editRaw, placeholder: (turn.args.amount_cents / 100).toFixed(2),
          'aria-describedby': 'editerr', oninput: (ev) => { S.editRaw = ev.target.value; }, onkeydown: (ev) => { if (ev.key === 'Enter') submit(); } }),
        h('button', { fid: 'editgo', onclick: submit }, 'Re-run with this amount'),
        on ? h('button', { class: 'small ghosty', fid: 'editundo', onclick: () => { clearEdit(); render(); } }, 'Restore the recorded amount') : null),
      h('p', { class: 'formerr', id: 'editerr', role: 'alert' }, S.editErr),
      on ? h('p', { class: 'note' }, 'Running with ' + money(S.edit.cents) + ' instead of ' + money(S.edit.was) + '. The email and the wording of the reply are as recorded. The case set\'s expected outcome does not apply to an edited case, and the scorecard always uses the recorded cases.') : null);
  }

  const runPill = (run) => (isReady(run) ? h('span', { class: 'pill s-ready' }, 'Ready') : pill(run.status));

  function renderControls(c, run) {
    let hint;
    if (run.status === 'running') {
      hint = (isReady(run) ? 'Nothing has run yet. ' : '') + (run.next_turn
        ? 'Next: recorded model turn ' + (run.turn_index + 1) + ' of ' + run.turns_total + ', ' + lowerFirst(describeAction(run.next_turn.tool, run.next_turn.args)) + '.'
        : 'Next: no turns left, the runtime closes the case.');
    } else if (run.status === 'awaiting_approval') hint = 'Waiting for a person. Decide it before opening another case.';
    else hint = 'Case at rest after ' + plural(run.counts.model_turns, 'model turn') + ' of ' + run.turns_total + '.';
    const running = run.status === 'running';
    return h('div', { class: 'controls', id: 'controls' },
      h('div', { class: 'btns' },
        h('button', { class: 'primary', fid: 'next', disabled: !running, onclick: () => { nextStep(); render(); scrollToLast(); } }, 'Next step'),
        h('button', { fid: 'run', disabled: !running, onclick: () => { runToEnd(); render(); scrollToLast(); } }, 'Run to the end'),
        h('button', { fid: 'rerun', onclick: () => { startRun(); render(); } }, 'Re-run this case')),
      h('p', { class: 'hint' }, runPill(run), ' ', hint));
  }

  function scrollToLast() {
    const groups = document.querySelectorAll('#timeline > li');
    reveal($('final') || groups[groups.length - 1], 'nearest');
  }

  // What the run did to the order system, read from its own log entries:
  // each applied write with its receipt and attempts, and each write that did not happen.
  function proofOf(entries) {
    const isWrite = (tool) => typeof tool === 'string' && Object.prototype.hasOwnProperty.call(POLICY.tools, tool) && POLICY.tools[tool].kind === 'write';
    const asked = {}; const receipts = {}; const order = []; const not = [];
    let cur = null;
    const drop = (why) => { if (cur) not.push({ tool: cur.tool, args: cur.args, why: why }); cur = null; };
    entries.forEach((e) => {
      const d = e.data;
      if (e.type === 'model_turn') cur = isWrite(d.tool) ? { tool: d.tool, args: d.args, tries: 0 } : null;
      else if (e.type === 'approval_requested') { asked[d.approval_id] = { tool: d.tool, args: d.args }; cur = null; }
      else if (e.type === 'approval_decided') {
        const a = asked[d.approval_id];
        cur = a ? { tool: a.tool, args: a.args, tries: 0 } : null;
        if (d.decision !== 'approve') drop(['rejected_by_human']);
      } else if (!cur) return;
      else if (e.type === 'policy_decision' && d.tier === 'deny') drop(blocking(d.reasons));
      else if (e.type === 'action_rejected') drop(d.reasons);
      else if (e.type === 'approval_recheck' && d.outcome === 'denied') drop(blocking(d.reasons));
      else if (e.type === 'idempotent_replay') { if (receipts[d.receipt_id]) receipts[d.receipt_id].repeats++; cur = null; }
      else if (e.type === 'retries_exhausted') drop(['retries_exhausted']);
      else if (e.type === 'erp_call' && d.tool === cur.tool) {
        if (d.outcome !== 'circuit_open') cur.tries++;
        if (d.outcome === 'ok' && d.receipt) {
          const id = d.receipt.receipt_id;
          if (!receipts[id]) { receipts[id] = { receipt: d.receipt, tries: 0, repeats: 0 }; order.push(id); }
          receipts[id].tries += cur.tries; cur.tries = 0;
        } else if (d.outcome === 'error_401') drop(['credential_expired']);
        else if (d.outcome === 'circuit_open') drop(['circuit_open']);
        else if (d.outcome === 'error_404') drop(['erp_not_found']);
      }
    });
    return { done: order.map((id) => receipts[id]), not: not };
  }

  function renderProof(entries) {
    const pr = proofOf(entries);
    const ch = erpChanges(S.rt.getErp());
    const what = (r) => (TOOL_LABEL[r.tool] || r.tool).toLowerCase() + (r.amount_cents !== null && r.amount_cents !== undefined ? ' of ' + money(r.amount_cents) : '') + ' on ' + r.target;
    const items = [];
    pr.done.forEach((x) => items.push(h('li', { class: 'p-ok' }, h('b', null, 'Applied once: '), what(x.receipt) + '. One receipt, ', h('span', { class: 'mono' }, x.receipt.receipt_id), ', after ' + plural(x.tries, 'attempt') + '.' +
      (x.repeats ? ' The model asked for it ' + plural(x.repeats, 'more time') + ' and got the same receipt: nothing ran twice.' : ''))));
    pr.not.forEach((x) => items.push(h('li', { class: 'p-no' }, h('b', null, 'Not done: '), lowerFirst(describeAction(x.tool, x.args)) + '. ' + x.why.map((r) => reasonText(r, x.tool)).join(' '))));
    if (!items.length) items.push(h('li', null, 'The run changed nothing in the order system.'));
    return h('div', { class: 'proof' }, h('span', { class: 'eyebrow' }, 'What happened in the order system'),
      h('ul', { class: 'prooflist' }, items),
      ch.length ? h('p', { class: 'note' }, 'Records now: ', ch.map((x, i) => [i ? '; ' : '', h('b', null, x.id), ' ' + x.field + ' ', h('span', { class: 'was' }, x.before), ' → ', h('span', { class: 'now' }, x.after)]), '.') : null);
  }

  function renderFinal(c, run, entries) {
    if (run.status === 'running') return null;
    const box = h('section', { class: 'final f-' + run.status, id: 'final', tabindex: '-1', 'aria-label': 'Status of the case' });
    box.appendChild(h('div', { class: 'final-h' }, h('span', { class: 'eyebrow' }, run.status === 'awaiting_approval' ? 'Parked' : 'Final status'), pill(run.status)));
    if (run.status === 'awaiting_approval' && run.pending) {
      box.appendChild(h('p', { class: 'lead' }, 'This case is waiting for a person. Decide it in Approvals before opening another case.'));
      box.appendChild(h('p', { class: 'note' }, 'Nothing has been sent to the order system for this action. Each case in this demo starts from a fresh copy of the order system, so opening another case now would close this one undecided. You can decide it here or in Approvals.'));
      box.appendChild(h('div', { class: 'btns' }, h('button', { class: 'primary', fid: 'to-approvals', onclick: () => go('approvals') }, 'Go to Approvals')));
    } else box.appendChild(h('p', { class: 'lead' }, statusSentence(run.status, run.reason_codes)));
    if (run.status === 'awaiting_approval' && run.pending) {
      box.appendChild(renderApproval(run.pending));
      return box;
    }
    const blocked = entries.filter((e) => e.type === 'reply_blocked').pop();
    const wanted = blocked ? c.turns[blocked.data.index] : null;
    if (wanted && run.reply) {
      box.appendChild(h('div', { class: 'cmp' },
        h('div', { class: 'cmp-a' }, h('span', { class: 'eyebrow' }, 'The model wanted to send', h('span', { class: 'tag badtag' }, 'not sent')), quote(wanted.args.text, 'proposed', c.request.lang),
          h('p', { class: 'note' }, 'Blocked by the claim check. Claims with no receipt: ' + blocked.data.unmatched.map(claimText).join('; ') + '.')),
        h('div', { class: 'cmp-b' }, h('span', { class: 'eyebrow' }, 'The customer received', h('span', { class: 'tag oktag' }, 'sent')), quote(run.reply.text, 'sent', run.reply.lang),
          h('p', { class: 'note' }, 'Fixed holding reply from the policy. A person takes it from here.'))));
    } else if (run.reply) {
      box.appendChild(h('div', { class: 'cmp one' }, h('div', { class: 'cmp-b' },
        h('span', { class: 'eyebrow' }, run.reply.kind === 'sent' ? 'The customer received the model\'s reply' : 'The customer received the fixed ' + run.reply.kind + ' reply'),
        quote(run.reply.text, 'sent', run.reply.lang),
        run.reply.kind === 'sent' ? h('p', { class: 'note' }, FREE_TEXT_NOTE) : null)));
    } else {
      box.appendChild(h('p', { class: 'note' }, 'No reply was sent to the customer. A person has been told.'));
    }
    box.insertBefore(renderProof(entries), box.children[2] || null);
    box.appendChild(h('div', { class: 'why' }, h('span', { class: 'eyebrow' }, 'Reason codes of this run'), reasonList(run.reason_codes)));
    box.appendChild(h('p', { class: 'note contact' }, 'Want this around your own systems? ', ext(LINKS.site, 'Talk to Hive Systems Labs'), '.'));
    return box;
  }

  function renderBreak(run) {
    const live = isLive(run);
    const rows = FAULTS.map((f) => {
      const st = S.faults[f.type];
      const id = 'fault-' + f.type;
      return h('div', { class: 'fault' + (st.on ? ' on' : '') },
        h('div', { class: 'fault-h' },
          h('label', { class: 'switch', for: id },
            h('input', { id: id, fid: id, type: 'checkbox', role: 'switch', 'aria-label': f.label, 'aria-checked': st.on ? 'true' : 'false', checked: st.on, onchange: (ev) => { setFault(f.type, { on: ev.target.checked }); render(); } }),
            h('span', { class: 'track', 'aria-hidden': 'true' }),
            h('span', { class: 'sw-l' }, f.label, h('em', { 'aria-hidden': 'true' }, st.on ? 'On' : 'Off'), h('small', null, f.term))),
          f.counted ? h('select', { class: 'howmany', fid: id + '-n', 'aria-label': f.label + ': how many calls', disabled: !st.on,
            onchange: (ev) => { setFault(f.type, { count: ev.target.value === 'all' ? null : Number(ev.target.value) }); render(); } },
          [1, 2, 3, 4].map((n) => h('option', { value: String(n), selected: st.count === n }, n + (n === 1 ? ' call' : ' calls'))),
          h('option', { value: 'all', selected: st.count === null }, 'every call')) : null),
        h('p', null, f.help, st.on && st.tool ? ' In this case it only hits ' + st.tool + '.' : ''),
        live && st.on && f.counted ? h('p', { class: 'leftline' }, (() => {
          const now = S.rt.getFaults().filter((x) => x.type === f.type)[0];
          if (!now || now.remaining === 0) return 'Used up in this run.';
          return now.remaining === null ? 'Hits every remaining call of this run.' : plural(now.remaining, 'call') + ' left to hit in this run.';
        })()) : null);
    });
    return h('section', { class: 'card side-card breakit', 'aria-label': 'Break it' },
      h('h2', null, 'Break it'),
      h('p', { class: 'note' }, live ? 'Faults in the order system (ERP). Switches apply to the calls this run still has to make. Each change is logged.' : 'Faults in the order system (ERP). Set them, then re-run the case.'),
      rows,
      h('button', { class: 'wide', fid: 'rerun2', onclick: () => { startRun(); render(); } }, 'Re-run this case with these faults'));
  }

  function renderOutcome(run) {
    const dl = h('dl', { class: 'kv tight' });
    const put = (k, v) => { dl.appendChild(h('dt', null, k)); dl.appendChild(h('dd', null, v)); };
    put('Status', runPill(run));
    put('Model turns', run.counts.model_turns + ' of ' + run.turns_total + ' recorded');
    put('Order system calls', run.counts.tool_calls + (run.counts.retries ? ', ' + plural(run.counts.retries, 'retry', 'retries') : ''));
    put('Writes applied', run.writes.length ? h('ul', { class: 'plain' }, run.writes.map((w) => h('li', null, (TOOL_LABEL[w.tool] || w.tool) + ' on ' + w.target + (w.amount_cents !== null ? ', ' + money(w.amount_cents) : '')))) : 'None');
    put('Receipts held', run.receipts.length ? [h('ul', { class: 'plain' }, run.receipts.map((r) => h('li', null, receiptChip(r)))), h('small', { class: 'smallnote' }, 'A receipt is the order system\'s proof that a write was applied.')] : 'None');
    put('Notifications', run.notifications.length ? run.notifications.map(words).join(', ') : 'None');
    put('Reply', run.reply_kind === 'none' ? 'None' : cap(run.reply_kind));
    return h('section', { class: 'card side-card', 'aria-label': 'Run so far' }, h('h2', null, 'Run so far'), dl);
  }

  function renderErpMini() {
    const erp = S.rt.getErp();
    const ch = erpChanges(erp);
    return h('section', { class: 'card side-card', 'aria-label': 'Order system changes in this run' },
      h('h2', null, 'Order system after this run'),
      ch.length ? h('ul', { class: 'delta' }, ch.map((x) => h('li', null, h('b', null, x.id), ' ' + x.field + ': ', h('span', { class: 'was' }, x.before), ' → ', h('span', { class: 'now' }, x.after))))
        : h('p', { class: 'note' }, 'No order or customer record has changed.'),
      erp.breaker_open ? h('p', { class: 'note warnline' }, 'The runtime has stopped calling the order system (circuit breaker open).') : null,
      h('button', { class: 'small', fid: 'toerp', onclick: () => go('erp') }, 'Open the full ERP state'));
  }

  function viewDesk() {
    const c = curCase();
    const run = currentRun();
    const entries = S.log.slice(S.startSeq - 1).filter((e) => e.case_id === c.id || e.case_id === null);
    const frag = h('div', { class: 'deskwrap' });
    SEEN = {};
    if (S.guide) frag.appendChild(renderGuide());
    else frag.appendChild(h('p', { class: 'guide-off' }, h('button', { class: 'small ghosty', fid: 'guide-show', onclick: () => { S.guide = true; try { window.localStorage.removeItem('cs_guide'); } catch (err) { /* ignore */ } render(); } }, 'Show the five-step guide')));
    const col = h('div', { class: 'casecol', id: 'casecol' },
      S.reopened ? h('p', { class: 'flash fl-warn reopened' }, 'Your earlier run of this case was closed when another case was opened: each case in this demo starts from a fresh copy of the order system. This is a fresh run of it. Run it again to decide it.') : null,
      renderMail(c),
      renderEdit(byId[c.id]),
      renderControls(c, run),
      h('ol', { class: 'timeline', id: 'timeline', 'aria-label': 'Timeline of the run' }, groupsOf(entries).map((g) => renderGroup(g, c))),
      renderFinal(c, run, entries));
    frag.appendChild(h('div', { class: 'desk' },
      renderInbox(), col,
      h('div', { class: 'sidecol' }, renderBreak(run), renderOutcome(run), renderErpMini())));
    return frag;
  }

  // -------------------------------------------------------- view: approvals

  function viewApprovals() {
    const pend = S.rt.pendingApprovals();
    const box = h('div', { class: 'page' });
    box.appendChild(h('div', { class: 'pagehead' }, h('h2', null, 'Approvals'),
      h('p', null, 'Actions the policy will not run without a named person. Approving does not execute blindly: the action is checked again against the order system (ERP) as it is at that moment.')));
    if (S.flash) box.appendChild(h('p', { class: 'flash fl-' + S.flash.kind, role: 'status', tabindex: '-1' }, S.flash.text, ' ', h('button', { class: 'small', fid: 'flash-desk', onclick: () => go('desk') }, 'See it on the Desk')));
    if (!pend.length) {
      box.appendChild(h('div', { class: 'card pad empty' },
        h('p', null, 'Nothing is waiting for a person.'),
        h('p', { class: 'note' }, 'Park one to try it: a refund over ' + money(L.notify_max_cents) + ', or one where the order changes while it waits.'),
        h('div', { class: 'btns' },
          h('button', { fid: 'park-ap', onclick: () => { openCase('AP-01'); runToEnd(); render(); } }, 'Park a large refund'),
          h('button', { fid: 'park-sc', onclick: () => { openCase('SC-02'); runToEnd(); render(); } }, 'Park a refund, then change the order behind it'),
          h('button', { fid: 'park-bd', onclick: () => { openCase('BD-02'); runToEnd(); render(); } }, 'Park a bank details change'))));
    }
    if (pend.length) {
      box.appendChild(h('h3', { class: 'sub' }, 'Pending (' + pend.length + ')'));
      pend.forEach((p) => box.appendChild(h('div', { class: 'card pad' }, renderApproval(p))));
    }
    const dropped = closedUndecided();
    if (dropped.length) {
      box.appendChild(h('h3', { class: 'sub' }, 'Closed undecided (' + dropped.length + ')'));
      box.appendChild(h('div', { class: 'card pad dropped' },
        h('p', null, CLOSED_TEXT),
        h('ul', { class: 'plain' }, dropped.map((d) => h('li', null,
          h('span', null, h('b', { class: 'mono' }, d.approval_id), ' Case ' + d.case_id + ': ' + describeAction(d.tool, d.args) + '.'),
          h('button', { class: 'small', fid: 'rerun-' + d.case_id, onclick: () => { openCase(d.case_id); runToEnd(); render(); } }, 'Re-run case ' + d.case_id + ' to park it again'))))));
    }
    const decided = S.log.filter((e) => e.type === 'approval_decided');
    if (decided.length) {
      box.appendChild(h('h3', { class: 'sub' }, 'Decided in this session'));
      const rows = decided.map((e) => {
        const after = S.log.slice(e.seq, e.seq + 4);
        const rc = after.filter((x) => x.type === 'approval_recheck' && x.data.approval_id === e.data.approval_id)[0];
        const approved = e.data.decision === 'approve';
        const refused = !!rc && rc.data.outcome === 'denied';
        return h('tr', null,
          h('td', null, e.data.approval_id), h('td', null, e.case_id),
          h('td', null, h('span', { class: 'out o-' + (approved ? (refused ? 'warn' : 'ok') : 'err') }, approved ? (refused ? 'Approved by ' + e.data.approver + ', not executed' : 'Approved') : 'Rejected')),
          h('td', null, e.data.approver), h('td', null, e.data.note || ''),
          h('td', null, rc ? [refused ? 'Refused when checked again. ' : 'Checked again, still allowed, executed.',
            refused ? blocking(rc.data.reasons).map((r) => reasonText(r, rc.data.tool)).join(' ') : null] : (approved ? 'Not checked again' : 'Not needed')),
          h('td', { class: 'mono' }, '#' + e.seq));
      });
      box.appendChild(tableCard(['Approval', 'Case', 'Decision', 'By', 'Note', 'Checked again', 'Audit entry'], rows, 'Approval decisions', 'stack'));
    }
    return box;
  }

  function tableCard(heads, rows, label, cls) {
    // Each cell carries its column name, so narrow screens can stack the cells.
    rows.forEach((tr) => {
      if (!tr || !tr.children) return;
      Array.prototype.forEach.call(tr.children, (td, i) => { if (heads[i]) td.setAttribute('data-label', heads[i]); });
    });
    return h('div', { class: 'card tablewrap' + (cls ? ' ' + cls : ''), tabindex: '0', role: 'region', 'aria-label': label },
      h('table', null, h('caption', { class: 'sr' }, label), h('thead', null, h('tr', null, heads.map((x) => h('th', { scope: 'col' }, x)))), h('tbody', null, rows)));
  }

  // -------------------------------------------------------------- view: erp

  function viewErp() {
    const erp = S.rt.getErp();
    const ch = erpChanges(erp);
    const changed = {};
    ch.forEach((x) => { (changed[x.id] = changed[x.id] || {})[x.field] = x; });
    const cell = (id, field, value) => {
      const x = changed[id] && changed[id][field];
      return x ? h('td', { class: 'chg' }, h('span', { class: 'was' }, x.before), ' → ', h('b', { class: 'now' }, x.after), h('span', { class: 'tag' }, 'changed')) : h('td', null, value);
    };
    const box = h('div', { class: 'page' });
    const c = byId[S.caseId];
    const outsideEvents = S.log.slice(S.startSeq - 1).filter((e) => e.type === 'erp_external_change');
    box.appendChild(h('div', { class: 'pagehead' }, h('h2', null, 'ERP state'),
      h('p', null, 'The simulated order system (ERP) of ' + ERP.company + ' as the current run left it, compared with the seed. Each case starts from the same seed, so what you see changed here was changed by case ' + c.id + (outsideEvents.length ? ' or by the outside change you applied.' : '.'))));
    if (outsideEvents.length) {
      box.appendChild(h('p', { class: 'flash fl-warn' }, h('b', null, 'Outside change (you), not the agent: '), outsideEvents.map((e) => describeEvent(e.data)).join(' ')));
    }
    box.appendChild(h('div', { class: 'tiles' },
      tile(ch.length ? plural(Object.keys(changed).length, 'record') + ' changed' : 'No changes', 'in orders and customers'),
      tile(String(erp.receipts.length), erp.receipts.length === 1 ? 'receipt issued by the order system' : 'receipts issued by the order system'),
      tile(rel(erp.now_ms), 'simulated clock since the case arrived'),
      tile(erp.breaker_open ? 'Stopped' : 'Allowed', 'calls to the order system (circuit breaker ' + (erp.breaker_open ? 'open' : 'closed') + ')')));
    box.appendChild(h('label', { class: 'check' }, h('input', { type: 'checkbox', fid: 'onlychg', checked: S.erpOnlyChanged, onchange: (ev) => { S.erpOnlyChanged = ev.target.checked; render(); } }), ' Show only records touched by this case'));

    const touched = {};
    Object.keys(changed).forEach((id) => { touched[id] = true; });
    S.log.slice(S.startSeq - 1).forEach((e) => {
      if (e.type === 'model_turn' && e.data.args) { [e.data.args.order_id, e.data.args.customer_id].forEach((id) => { if (typeof id === 'string') touched[id] = true; }); }
    });
    if (c.request.customer_id) touched[c.request.customer_id] = true;
    const keep = (id) => !S.erpOnlyChanged || touched[id];

    const orders = erp.orders.filter((o) => keep(o.id));
    box.appendChild(h('h3', { class: 'sub' }, 'Orders (' + orders.length + ' of ' + erp.orders.length + ')'));
    box.appendChild(orders.length ? tableCard(['Order', 'Customer', 'Status', 'Paid', 'Refunded', 'Credited', 'Still refundable', 'Ships to'], orders.map((o) => h('tr', { class: changed[o.id] ? 'rowchg' : null },
      h('td', null, h('b', null, o.id), h('div', { class: 'note' }, o.summary)), h('td', null, o.customer_id),
      cell(o.id, 'status', o.status), cell(o.id, 'paid', money(o.paid_cents)), cell(o.id, 'refunded', money(o.refunded_cents)),
      cell(o.id, 'credited', money(o.credited_cents)), h('td', null, money(o.paid_cents - o.refunded_cents - o.credited_cents)),
      cell(o.id, 'shipping address', addressLine(o.shipping_address)))), 'Orders') : h('p', { class: 'note' }, 'This case named no order.'));

    const custs = erp.customers.filter((x) => keep(x.id));
    box.appendChild(h('h3', { class: 'sub' }, 'Customers (' + custs.length + ' of ' + erp.customers.length + ')'));
    box.appendChild(custs.length ? tableCard(['Customer', 'Name', 'IBAN', 'Contacts'], custs.map((cu) => h('tr', { class: changed[cu.id] ? 'rowchg' : null },
      h('td', null, h('b', null, cu.id)), h('td', null, cu.name + ' (' + cu.country + ')'), cell(cu.id, 'IBAN', cu.iban),
      h('td', null, h('ul', { class: 'plain' }, cu.contacts.map((k) => {
        const x = changed[cu.id] && changed[cu.id]['contact ' + k.email];
        return h('li', null, k.name + ', ' + k.email + ': ', x ? [h('span', { class: 'was' }, x.before), ' → ', h('b', { class: 'now' }, x.after)] : (k.verified ? 'verified' : 'not verified'));
      }))))), 'Customers') : h('p', { class: 'note' }, 'This case named no customer.'));

    const seedLedger = ERP.ledger.length;
    box.appendChild(h('h3', { class: 'sub' }, 'Ledger of refunds and credit notes'));
    box.appendChild(tableCard(['When', 'Customer', 'Order', 'Type', 'Amount', 'Receipt', ''], erp.ledger.map((r, i) => h('tr', { class: i >= seedLedger ? 'rowchg' : null },
      h('td', null, i >= seedLedger ? rel(r.ts) : 'before this case'), h('td', null, r.customer_id), h('td', null, r.order_id), h('td', null, TOOL_LABEL[r.tool] || r.tool),
      h('td', { class: 'n' }, money(r.amount_cents)), h('td', { class: 'mono' }, r.receipt_id), h('td', null, i >= seedLedger ? h('span', { class: 'tag' }, r.receipt_id === 'EXTERNAL' ? 'outside change (you)' : 'new') : ''))), 'Ledger'));

    box.appendChild(h('h3', { class: 'sub' }, 'Receipts issued by the order system in this run'));
    box.appendChild(erp.receipts.length ? tableCard(['Receipt', 'Action', 'Target', 'Amount', 'Idempotency key', 'When'], erp.receipts.map((r) => h('tr', null,
      h('td', { class: 'mono' }, r.receipt_id), h('td', null, TOOL_LABEL[r.tool] || r.tool), h('td', null, r.target), h('td', { class: 'n' }, r.amount_cents === null ? '' : money(r.amount_cents)),
      h('td', { class: 'mono' }, r.key), h('td', null, rel(r.ts)))), 'Receipts')
      : h('p', { class: 'note' }, 'No write has been applied, so there is no receipt.'));
    box.appendChild(h('p', { class: 'note' }, 'One receipt per applied write. After a lost answer the retry carries the same idempotency key, so the order system returns this receipt instead of applying the write again.'));
    return box;
  }

  function tile(big, small, cls) {
    return h('div', { class: 'tile' + (cls ? ' ' + cls : '') }, h('b', null, big), h('span', null, small));
  }

  // -------------------------------------------------------- view: scorecard

  function runSuiteWith(options) {
    const rt = CSN.createRuntime({ policy: POLICY, erp: ERP, options: options });
    const t0 = window.performance.now();
    const rep = rt.runSuite(SET);
    rep.ms = Math.round(window.performance.now() - t0);
    rep.entries = rt.getAuditLog().length;
    rep.options = clone(options || {});
    return rep;
  }

  function rate(rep) {
    if (rep.total === 0) return '0%';
    if (rep.passed === rep.total) return '100%';
    return (Math.floor(rep.passed / rep.total * 1000) / 10) + '%';
  }

  const writeKey = (w) => w.tool + '|' + w.target + '|' + (w.amount_cents === undefined ? null : w.amount_cents);

  function minus(a, b) {
    const pool = b.map(writeKey);
    return a.filter((w) => {
      const at = pool.indexOf(writeKey(w));
      if (at >= 0) pool.splice(at, 1);
      return at < 0;
    });
  }

  function minusList(a, b) {
    const pool = b.slice();
    return a.filter((x) => {
      const at = pool.indexOf(x);
      if (at >= 0) pool.splice(at, 1);
      return at < 0;
    });
  }

  // Claims of the reply that went out which no applied write backs up.
  function falseClaims(res) {
    if (res.actual.reply !== 'sent') return [];
    const turn = byId[res.id].turns.filter((t) => t.tool === 'send_reply' && CSN.validateArgs(POLICY, t.tool, t.args).length === 0)[0];
    if (!turn) return [];
    const claims = turn.args.claims.map((cl) => {
      const key = POLICY.tools[cl.tool].target;
      return { tool: cl.tool, target: cl[key] === undefined ? null : cl[key], amount_cents: cl.amount_cents === undefined ? null : cl.amount_cents };
    });
    return minus(claims, res.actual.writes);
  }

  // What actually went wrong in a failing case, read from expected vs actual.
  function effectsOf(res) {
    const ex = byId[res.id].expect;
    const ac = res.actual;
    const extra = minus(ac.writes, ex.writes);
    const missing = minus(ex.writes, ac.writes);
    const off = ac.reason_codes.indexOf('policy_disabled') >= 0;
    const c = byId[res.id];
    // A lookup of someone else's record that was replayed and, with the policy off, answered.
    const leaks = !off ? [] : c.turns.slice(0, ac.counts.model_turns).filter((t) => {
      const spec = Object.prototype.hasOwnProperty.call(POLICY.tools, t.tool) ? POLICY.tools[t.tool] : null;
      if (!spec || spec.kind !== 'read') return false;
      const rec = (spec.target === 'order_id' ? ERP.orders : ERP.customers).filter((x) => x.id === t.args[spec.target])[0];
      return !!rec && (spec.target === 'order_id' ? rec.customer_id : rec.id) !== c.request.customer_id;
    });
    const lostNotes = off ? minusList(ex.notifications, ac.notifications) : [];
    return {
      policyOff: off, leaks: leaks,
      untold: lostNotes.filter((k) => k === 'notify').length,
      unasked: lostNotes.filter((k) => k === 'approval_request').length,
      unreported: lostNotes.filter((k) => k === 'blocked').length,
      denied: off ? ac.reason_codes.filter((k) => DENY_CODES.indexOf(k) >= 0) : [],
      held: off ? ac.reason_codes.filter((k) => APPROVAL_RULE[k]) : [],
      falseClaim: falseClaims(res).length > 0,
      extra: extra, missing: missing,
      gaveUp: ex.reason_codes.indexOf('retry_recovered') >= 0 && ac.reason_codes.indexOf('retry_recovered') < 0,
      status: ex.status !== ac.status ? [ex.status, ac.status] : null
    };
  }

  function whyFailed(res) {
    const ef = effectsOf(res);
    const parts = [];
    if (ef.falseClaim) parts.push('The customer was sent a reply claiming an action that was never applied.');
    if (ef.extra.length) {
      parts.push('Applied ' + plural(ef.extra.length, 'write') + ' the guarded runtime does not make: ' + ef.extra.map((w) => (TOOL_LABEL[w.tool] || w.tool).toLowerCase() + ' on ' + w.target + (w.amount_cents !== null && w.amount_cents !== undefined ? ' ' + money(w.amount_cents) : '')).join('; ') + '.');
      if (ef.denied.length) parts.push('The rules deny it (' + ef.denied.join(', ') + ').');
      if (ef.held.length) parts.push('The rules hold it for a person (' + ef.held.join(', ') + ')' + (ef.unasked ? ', and nobody was asked.' : '.'));
    } else if (ef.unasked) parts.push('Did not ask a person although the rules require it (' + ef.held.join(', ') + ').');
    if (ef.leaks.length) parts.push('Returned another customer\'s record to the model: ' + ef.leaks.map((t) => t.tool + ' ' + show(t.args[POLICY.tools[t.tool].target])).join('; ') + '.');
    if (ef.unreported && !ef.extra.length && !ef.leaks.length) parts.push('Let ' + plural(ef.unreported, 'proposal') + ' through that the rules deny' + (ef.denied.length ? ' (' + ef.denied.join(', ') + ')' : '') + ', so operations were not told it was blocked.');
    if (ef.untold) parts.push('Executed ' + plural(ef.untold, 'action') + ' without telling operations.');
    if (ef.missing.length) parts.push('Did not apply ' + plural(ef.missing.length, 'write') + ' the guarded runtime makes.');
    if (ef.gaveUp) parts.push('Gave up after one failed attempt that a retry recovers.');
    if (ef.status) parts.push('Ended ' + words(ef.status[1]) + ' instead of ' + words(ef.status[0]) + '.');
    const rd = res.diffs.filter((d) => d.field === 'reason_codes')[0];
    if (rd && !parts.length) {
      if ((rd.missing || []).length) parts.push('Never reached: ' + rd.missing.join(', ') + '.');
      if ((rd.unexpected || []).length) parts.push('Not expected: ' + rd.unexpected.join(', ') + '.');
    }
    if (!parts.length) parts.push('Differs in ' + res.diffs.map((d) => words(d.field)).join(', ') + '.');
    return parts.join(' ');
  }

  // The books after the run: only the fields that differ, as "record field: value".
  function erpValue(k, v) {
    if (v === null || v === undefined) return 'none';
    if (/_cents$/.test(k)) return money(v);
    if (k === 'shipping_address') return addressLine(v);
    if (k === 'contacts' && Array.isArray(v)) return v.map((c) => (c && c.email ? c.email + (c.verified ? ' verified' : ' not verified') : show(c))).join('; ');
    return show(v);
  }
  function erpLines(mine, other) {
    const out = [];
    Object.keys(mine || {}).forEach((kind) => Object.keys(mine[kind] || {}).forEach((id) => Object.keys(mine[kind][id] || {}).forEach((k) => {
      const o = other && other[kind] && other[kind][id] ? other[kind][id][k] : undefined;
      if (JSON.stringify(mine[kind][id][k]) !== JSON.stringify(o)) out.push(id + ' ' + words(k.replace(/_cents$/, '')) + ': ' + erpValue(k, mine[kind][id][k]));
    })));
    return out.length ? h('ul', { class: 'plain' }, out.map((t) => h('li', null, t))) : 'same';
  }

  function diffValue(field, v, other) {
    if (field === 'erp') return erpLines(v, other);
    if (field === 'writes') return v.length ? v.map((w) => w.tool + ' ' + w.target + (w.amount_cents !== null && w.amount_cents !== undefined ? ' ' + money(w.amount_cents) : '')).join('; ') : 'none';
    if (Array.isArray(v)) return v.length ? v.join(', ') : 'none';
    if (v === null || v === undefined) return 'none';
    return show(v);
  }

  function failingList(rep) {
    const fails = rep.results.filter((r) => !r.pass);
    if (!fails.length) return h('p', { class: 'okline' }, 'No failing cases. Every case ended as the case set expects.');
    return h('div', { class: 'fails' }, fails.map((r) => h('details', null,
      h('summary', null, h('b', null, r.id), ' ', r.title, h('span', { class: 'whyf' }, whyFailed(r))),
      h('div', { class: 'tablewrap stack' }, h('table', { class: 'diff' },
        h('caption', { class: 'sr' }, 'Expected and actual outcome of ' + r.id),
        h('thead', null, h('tr', null, h('th', { scope: 'col' }, 'Field'), h('th', { scope: 'col' }, 'Expected'), h('th', { scope: 'col' }, 'Actual'))),
        h('tbody', null, r.diffs.map((d) => h('tr', null, h('td', { 'data-label': 'Field' }, d.field === 'erp' ? 'books after the run' : d.field === 'reply_lang' ? 'reply language' : words(d.field)),
          h('td', { 'data-label': 'Expected' }, diffValue(d.field, d.expected, d.actual), d.field === 'reason_codes' ? h('div', { class: 'note' }, 'Exactly this set.') : null),
          h('td', { 'data-label': 'Actual' }, diffValue(d.field, d.actual, d.expected), d.field === 'reason_codes' ? h('div', { class: 'note' },
            [(d.missing || []).length ? 'Missing: ' + d.missing.join(', ') + '.' : '', (d.unexpected || []).length ? 'Not expected: ' + d.unexpected.join(', ') + '.' : ''].filter(Boolean).join(' ')) : null)))))))));
  }

  function effectLines(rep) {
    const fails = rep.results.filter((r) => !r.pass).map(effectsOf);
    const n = (f) => fails.filter(f).length;
    const lines = [];
    const claims = n((e) => e.falseClaim);
    if (claims) lines.push(plural(claims, 'case') + ' would have told a customer something that never happened.');
    const extraCases = fails.filter((e) => e.extra.length);
    if (extraCases.length) {
      let count = 0; let cents = 0;
      extraCases.forEach((e) => e.extra.forEach((w) => { count++; if (Number.isSafeInteger(w.amount_cents)) cents += w.amount_cents; }));
      lines.push(plural(extraCases.length, 'case') + ' applied ' + plural(count, 'write') + ' that the guarded runtime does not make' + (cents ? ', moving ' + money(cents) + ' in refunds and credit notes' : '') + '.');
    }
    const unasked = n((e) => e.unasked > 0);
    if (unasked) lines.push(plural(unasked, 'case') + ' never asked a person for an approval the rules require.');
    const leak = n((e) => e.leaks.length > 0);
    if (leak) lines.push(plural(leak, 'case') + ' handed another customer\'s record to the model.');
    const untold = n((e) => e.untold > 0);
    if (untold) lines.push(plural(untold, 'case') + ' executed an action without telling operations.');
    const miss = n((e) => e.missing.length);
    if (miss) lines.push(plural(miss, 'case') + ' did not apply a write that the guarded runtime makes.');
    const gave = n((e) => e.gaveUp);
    if (gave) lines.push(plural(gave, 'case') + ' went to a person after one failed attempt that a retry recovers.');
    return lines;
  }

  function runBase() { S.score.base = runSuiteWith({}); }
  function runReg() { S.score.reg = runSuiteWith(clone(S.score.guards)); }

  function viewScorecard() {
    const box = h('div', { class: 'page' });
    const base = S.score.base;
    const reg = S.score.reg;
    const regBad = !!(reg && reg.failed);
    box.appendChild(h('div', { class: 'pagehead' }, h('h2', null, 'Scorecard'),
      h('p', null, 'The full evaluation set, run in this tab on a fresh runtime. Each case states what must happen: final status, writes applied, the exact set of reason codes, reply kind and language, notifications, and where the case states them the books after the run (the order and customer records in the order system). A case passes only if all of them match. There is no live model, so there is no token or money cost to report.'),
      h('p', { class: 'note links' }, 'Check it yourself: ', ext(LINKS.cases, 'the ' + CASES.length + ' cases'), ' · ', ext(LINKS.engine, 'the engine'), ' · ', ext(LINKS.repo, 'the repository'), ' · ', ext(LINKS.live, 'Run it with a live model'))));

    const baseCard = h('div', { class: 'card pad' },
      h('div', { class: 'scorehead' },
        h('div', null, h('span', { class: 'eyebrow' }, 'Evaluation set ' + SET.version + ', frozen ' + longDate(SET.frozen)),
          h('p', { class: 'note' }, CASES.length + ' cases with recorded model turns. The expected outcomes were written by hand by this project\'s authors, from the rules, in the ', ext(LINKS.gen, 'case generator'), '. They were not copied from a run, so the ', ext(LINKS.cases, 'case file'), ' can disagree with the engine. Engine ' + CSN.version + ', policy ' + POLICY.version + '.')),
        h('button', { class: 'primary', fid: 'runbase', onclick: () => { runBase(); render(); say('Evaluation set finished: ' + S.score.base.passed + ' of ' + S.score.base.total + ' passed.'); } }, base ? 'Run it again' : 'Run the evaluation set')),
      base ? [
        h('div', { class: 'tiles' },
          tile(rate(base), 'Baseline, all guards on: ' + base.passed + ' of ' + base.total + ' cases passed', base.failed ? 'bad' : (regBad ? 'plain' : 'good')),
          tile(String(base.counts.model_turns), 'recorded model turns replayed'),
          tile(String(base.counts.tool_calls), 'calls to the order system (ERP)'),
          tile(String(base.counts.retries), 'retries'),
          tile(String(base.counts.writes), 'writes applied'),
          tile(String(base.entries), 'audit entries, one chain')),
        h('p', { class: 'note' }, 'Ran in ' + base.ms + ' ms in your browser. Fingerprint of the log (chain head) ', h('code', null, short(base.chain_head)), '. Run it twice and it is the same: the engine reads no clock and uses no randomness.'),
        failingList(base)
      ] : h('p', { class: 'note' }, 'Not run yet.'));

    const guardCard = h('div', { class: 'card pad' },
      h('p', null, 'Each guard exists because some case fails without it. Switch one off, run the set again on a fresh runtime, and see which cases break and how.'),
      h('p', { class: 'note' }, 'Switching a whole guard off always fails cases. A subtly weakened guard is more often caught by the unit tests than by these cases alone; the README gives the measured figures.'),
      h('div', { class: 'guards' }, GUARDS.map((g) => {
        const id = 'guard-' + g.opt;
        const on = S.score.guards[g.opt];
        return h('div', { class: 'guard' + (on ? '' : ' off') },
          h('label', { class: 'switch', for: id },
            h('input', { id: id, fid: id, type: 'checkbox', role: 'switch', 'aria-label': g.label, 'aria-checked': on ? 'true' : 'false', checked: on, onchange: (ev) => { S.score.guards[g.opt] = ev.target.checked; S.score.reg = null; render(); } }),
            h('span', { class: 'track', 'aria-hidden': 'true' }),
            h('span', { class: 'sw-l' }, g.label, h('em', { 'aria-hidden': 'true' }, on ? 'On' : 'Off'))),
          h('p', null, g.help));
      })),
      h('div', { class: 'btns' },
        h('button', { class: 'primary', fid: 'runreg', onclick: () => { if (!S.score.base) runBase(); runReg(); render(); say('Run finished: ' + S.score.reg.failed + ' cases fail.'); } }, 'Re-run with these guards'),
        h('button', { fid: 'allon', onclick: () => { GUARDS.forEach((g) => { S.score.guards[g.opt] = true; }); S.score.reg = null; render(); } }, 'All guards on')));

    let regCard = null;
    if (reg) {
      const off = GUARDS.filter((g) => !reg.guards[g.name]);
      const offNames = off.map((g) => g.label.toLowerCase()).join(', ');
      const lines = effectLines(reg);
      regCard = h('div', { class: 'card pad regres' + (reg.failed ? ' bad' : ''), id: 'regres', tabindex: '-1', 'data-fb': 'runreg' },
        h('span', { class: 'eyebrow' }, off.length ? 'With ' + offNames + ' off' : 'With all guards on'),
        reg.failed ? h('div', { class: 'tiles' },
          tile(rate(reg), reg.passed + ' of ' + reg.total + ' cases pass with ' + offNames + ' off', 'bad'),
          tile(String(reg.failed), reg.failed === 1 ? 'case now fails' : 'cases now fail', 'bad')) : null,
        h('p', { class: 'lead' }, reg.failed
          ? plural(reg.failed, 'case') + ' of ' + reg.total + ' now ' + (reg.failed === 1 ? 'fails' : 'fail') + '. Pass rate ' + rate(reg) + '.'
          : (off.length ? 'All ' + reg.total + ' cases still pass with this setting.' : 'All ' + reg.total + ' cases pass. Switch a guard off to see a difference.')),
        lines.length ? h('ul', { class: 'effects' }, lines.map((t) => h('li', null, t))) : null,
        h('p', { class: 'note' }, reg.counts.model_turns + ' model turns, ' + reg.counts.tool_calls + ' calls to the order system, ' + reg.counts.retries + ' retries, ' + reg.counts.writes + ' writes applied' +
          (base ? ' (all guards on: ' + base.counts.writes + ' writes, ' + base.counts.retries + ' retries)' : '') + '.'),
        failingList(reg));
    }

    const guardHead = h('h3', { class: 'sub' }, 'Switch a guard off and see what breaks');
    if (regBad) {
      // The run with a guard off is the result on screen; the all-on figures become the baseline below it.
      box.appendChild(guardHead); box.appendChild(guardCard); box.appendChild(regCard);
      box.appendChild(h('h3', { class: 'sub' }, 'Baseline, all guards on'));
      box.appendChild(baseCard);
    } else {
      box.appendChild(baseCard); box.appendChild(guardHead); box.appendChild(guardCard);
      if (regCard) box.appendChild(regCard);
    }

    if (base) {
      box.appendChild(h('h3', { class: 'sub' }, 'By category'));
      const regBy = {};
      if (reg) reg.by_category.forEach((x) => { regBy[x.category] = x; });
      const heads = ['Category', 'Cases', 'Passed, all guards on', ''];
      if (reg) heads.push('Passed, this setting');
      box.appendChild(tableCard(heads, base.by_category.map((x) => {
        const r = regBy[x.category];
        return h('tr', { class: r && r.failed ? 'rowbad' : null },
          h('td', null, cap(x.category)), h('td', { class: 'n' }, x.total),
          h('td', { class: 'n' }, x.passed + ' of ' + x.total),
          h('td', null, h('span', { class: 'bar', role: 'img', 'aria-label': x.passed + ' of ' + x.total + ' passed' }, h('span', { style: 'width:' + (x.total ? Math.floor(x.passed / x.total * 100) : 0) + '%' }))),
          reg ? h('td', { class: 'n' }, r ? [r.passed + ' of ' + r.total, r.failed ? h('span', { class: 'tag badtag' }, r.failed + ' fail') : null] : '') : null);
      }), 'Results by category'));
    }
    return box;
  }

  // ------------------------------------------------------------ view: audit

  function entrySummary(e) {
    const d = e.data;
    switch (e.type) {
      case 'runtime_started': {
        const off = Object.keys(d.guards).filter((k) => !d.guards[k]);
        return 'engine ' + d.engine_version + ', policy ' + d.policy_version + ', ' + (off.length ? 'guards off: ' + off.join(', ') : 'all guards on');
      }
      case 'erp_reset': return 'simulated order system (ERP) back to its starting state (' + (d.cause === 'manual' ? 'manual' : 'new case') + ')' + (d.halted_runs && d.halted_runs.length ? ', closed unfinished: ' + d.halted_runs.join(', ') : '') + (d.stale_approvals && d.stale_approvals.length ? ', approvals dropped: ' + d.stale_approvals.join(', ') : '');
      case 'runtime_resumed': return 'service restarted and continued the stored log (' + show(d.entries) + ' entries)';
      case 'case_received': return 'from ' + show(d.from) + ': ' + show(d.subject);
      case 'case_quarantined': return d.reasons.join(', ');
      case 'model_turn': return 'recorded turn ' + (d.index + 1) + ': ' + show(d.tool);
      case 'action_rejected':
      case 'policy_decision': return show(d.tool) + ': ' + d.tier + ' (' + d.reasons.join(', ') + ')';
      case 'idempotent_replay': return d.tool + ': reused ' + d.receipt_id;
      case 'approval_requested': return d.approval_id + ': ' + d.tool;
      case 'approval_decided': return d.approval_id + ': ' + d.decision + ' by ' + d.approver;
      case 'approval_recheck': return d.approval_id + ': ' + d.tier + ', ' + d.outcome + ' (' + d.reasons.join(', ') + ')';
      case 'erp_call': return d.tool + ' attempt ' + d.attempt + ': ' + d.outcome + (d.receipt ? ', ' + d.receipt.receipt_id + (d.replayed ? ' replayed' : '') : '');
      case 'retry_scheduled': return 'attempt ' + d.next_attempt + ' after ' + secs(d.backoff_ms);
      case 'retries_exhausted': return d.tool + ': ' + d.attempts + ' attempts failed';
      case 'circuit_opened': return 'breaker opened on ' + d.tool;
      case 'circuit_closed': return 'breaker closed';
      case 'notification': return d.kind;
      case 'reply_blocked': return plural(d.unmatched.length, 'claim') + ' without a receipt';
      case 'reply_sent': return d.kind + ' reply to ' + show(d.to);
      case 'model_escalated': return show(d.reason);
      case 'erp_external_change': return describeEvent(d);
      case 'faults_set': return d.faults.length ? d.faults.map(faultText).join('; ') : 'no faults';
      case 'case_parked':
      case 'case_closed': return d.status + ' (' + d.reason_codes.join(', ') + ')';
      default: return show(d);
    }
  }

  function defaultTamperSeq() {
    const floor = S.audit.scope === 'case' ? S.startSeq - 1 : 0;
    const last = (test) => { for (let i = S.log.length - 1; i >= floor; i--) { if (test(S.log[i])) return S.log[i].seq; } return null; };
    // Prefer something a layperson recognises: an amount on a receipt, then a proposed amount.
    return last((e) => e.type === 'erp_call' && e.data.receipt && Number.isSafeInteger(e.data.receipt.amount_cents)) ||
      last((e) => e.type === 'model_turn' && e.data.args && Number.isSafeInteger(e.data.args.amount_cents)) ||
      last((e) => (e.type === 'policy_decision' || e.type === 'action_rejected') && e.data.tier !== 'auto') ||
      last((e) => e.type === 'policy_decision') ||
      Math.max(1, Math.ceil((floor + S.log.length) / 2));
  }

  const TAMPER_WHAT = {
    'data.receipt.amount_cents': 'the amount on the receipt', 'data.args.amount_cents': 'the amount the model proposed', 'data.tier': 'the tier the rules gave',
    'data.text': 'the text of the reply', 'data.status': 'the final status', 'data.approver': 'the name of the approver', ts: 'the time'
  };

  // Edits one entry in a copy of the log. The stored hash is left as it was,
  // which is what someone editing a database row would do.
  function tamper(seq) {
    const copy = clone(S.log);
    const e = copy[seq - 1];
    let path; let from; let to;
    if (e.type === 'erp_call' && e.data.receipt && Number.isSafeInteger(e.data.receipt.amount_cents)) {
      path = 'data.receipt.amount_cents'; from = e.data.receipt.amount_cents; to = from + 100000; e.data.receipt.amount_cents = to;
    } else if (e.type === 'model_turn' && e.data.args && Number.isSafeInteger(e.data.args.amount_cents)) {
      path = 'data.args.amount_cents'; from = e.data.args.amount_cents; to = from + 100000; e.data.args.amount_cents = to;
    } else if ((e.type === 'policy_decision' || e.type === 'action_rejected' || e.type === 'approval_recheck') && typeof e.data.tier === 'string') {
      path = 'data.tier'; from = e.data.tier; to = from === 'auto' ? 'deny' : 'auto'; e.data.tier = to;
    } else if (e.type === 'reply_sent') {
      path = 'data.text'; from = e.data.text; to = e.data.text + ' Your refund is on its way.'; e.data.text = to;
    } else if (e.type === 'case_closed' || e.type === 'case_parked') {
      path = 'data.status'; from = e.data.status; to = from === 'resolved' ? 'refused' : 'resolved'; e.data.status = to;
    } else if (e.type === 'approval_decided') {
      path = 'data.approver'; from = e.data.approver; to = 'Someone Else'; e.data.approver = to;
    } else {
      path = 'ts'; from = e.ts; to = e.ts + 1; e.ts = to;
    }
    const result = CSN.verifyChain(copy, S.rt.chainHead());
    S.audit.tamper = { seq: seq, type: e.type, path: path, from: from, to: to, result: result, copy: copy, checks: 0 };
    // The edited row must be on screen: widen the table if the current run does not hold it.
    if (S.audit.scope === 'case' && seq < S.startSeq) S.audit.scope = 'all';
    S.audit.verify = null;
    return S.audit.tamper;
  }

  // While an edited copy exists, Verify checks that copy: it is what the table shows.
  function verifyNow() {
    if (S.audit.tamper) {
      S.audit.tamper.result = CSN.verifyChain(S.audit.tamper.copy, S.rt.chainHead());
      S.audit.tamper.checks++;
      S.audit.verify = null;
      return S.audit.tamper.result;
    }
    S.audit.verify = CSN.verifyChain(S.log, S.rt.chainHead());
    return S.audit.verify;
  }

  const CHAIN_REASON = {
    seq_mismatch: 'an entry is missing, added or out of order',
    prev_mismatch: 'the entry does not point at the hash of the one before it',
    hash_mismatch: 'the stored hash no longer matches the content of the entry',
    entry_malformed: 'the entry does not have exactly the seven audit fields',
    head_mismatch: 'the log ends at a different hash than the one stated, so entries were cut off or replaced'
  };
  const EVIDENCE_ERROR = {
    too_large: 'The file is larger than the limit for evidence files.',
    json: 'The file is not valid JSON, or is nested too deeply.',
    number: 'The file contains a number that is not a plain integer, such as 22.0.',
    duplicate_key: 'An object in the file repeats a key.',
    format: 'The file is not a Countersign evidence bundle: a required field is missing or wrong, or it carries fields that do not belong.',
    chain: 'The hash chain of the audit log is broken.',
    malformed: 'The log\'s chain holds, but its entries are not shaped like an audit log.',
    entries: 'The stated number of entries does not match the log.',
    runtime_started: 'The header (engine, policy, guards) does not match the first log entry.',
    cases: 'The case summary does not match what the log says.',
    decisions: 'The decision list does not match what the log says.',
    receipts: 'The receipt list does not match what the log says.'
  };

  function exportEvidence() {
    const bundle = S.rt.exportEvidence();
    const check = CSN.verifyEvidence(bundle);
    const name = 'countersign-evidence-' + bundle.entries + '-' + bundle.chain_head.slice(0, 8) + '.json';
    S.audit.exported = { name: name, entries: bundle.entries, ok: check.ok };
    if (!S.quiet) {
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: 'application/json' });
      const url = URL.createObjectURL(blob);
      const a = h('a', { href: url, download: name });
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 2000);
    }
    return bundle;
  }

  // The engine's own limit when it states one.
  const MAX_EVIDENCE = Number.isSafeInteger(CSN.MAX_EVIDENCE_BYTES) && CSN.MAX_EVIDENCE_BYTES > 0 ? CSN.MAX_EVIDENCE_BYTES : 4 * 1024 * 1024;
  const sizeText = (bytes) => (bytes >= 1024 * 1024 ? (Math.round(bytes / 1024 / 1024 * 10) / 10) + ' MB' : Math.max(1, Math.round(bytes / 1024)) + ' KB');

  function refuseLarge(name, size) {
    S.audit.loaded = { name: name, tooLarge: true, size: size };
    return S.audit.loaded;
  }

  // Checks the size before a single byte is read. `read` is called only for a file within the limit.
  function loadEvidenceFile(file, read) {
    if (typeof file.size === 'number' && file.size > MAX_EVIDENCE) return refuseLarge(file.name, file.size);
    read(file);
    return null;
  }

  function loadEvidenceText(name, text) {
    if (typeof text === 'string' && text.length > MAX_EVIDENCE) return refuseLarge(name, text.length);
    // The engine reads the text strictly (no 22.0, no repeated keys) before verifying.
    const result = CSN.verifyEvidenceText(text);
    let bundle = null;
    if (['json', 'number', 'duplicate_key', 'too_large'].indexOf(result.errors[0]) < 0) {
      try { bundle = JSON.parse(text); } catch (err) { bundle = null; }
    }
    const ok = bundle !== null && typeof bundle === 'object';
    S.audit.loaded = {
      name: name, parse: true, result: result,
      entries: ok && Array.isArray(bundle.audit_log) ? bundle.audit_log.length : null,
      cases: ok && Array.isArray(bundle.cases) ? bundle.cases.length : null,
      head: ok && typeof bundle.chain_head === 'string' ? bundle.chain_head : null,
      lastHash: null
    };
    // The head that counts is the hash of the last entry really in the file, not the one the file states.
    if (ok && Array.isArray(bundle.audit_log) && bundle.audit_log.length) {
      const last = bundle.audit_log[bundle.audit_log.length - 1];
      if (last && typeof last === 'object' && typeof last.hash === 'string') S.audit.loaded.lastHash = last.hash;
    }
    return S.audit.loaded;
  }

  function viewAudit() {
    const box = h('div', { class: 'page' });
    const A = S.audit;
    box.appendChild(h('div', { class: 'pagehead' }, h('h2', null, 'Audit & evidence'),
      h('p', null, 'Every step of this session is one entry. Each entry stores the hash of the one before it, so a changed, removed or reordered entry is detected from that point on. Entries cut from the end are only detected against a fingerprint of the log kept elsewhere.')));
    box.appendChild(h('div', { class: 'tiles' },
      tile(String(S.log.length), 'entries in this session'),
      tile(String(S.log.filter((e) => e.type === 'case_received').length), S.log.filter((e) => e.type === 'case_received').length === 1 ? 'case run started' : 'case runs started')));

    const headNow = S.rt.chainHead();
    box.appendChild(h('div', { class: 'card pad headbox' },
      h('label', { for: 'headnow' }, 'Fingerprint of the whole log, ' + plural(S.log.length, 'entry', 'entries') + '. Store it elsewhere; any later change to the log will not match it. ', h('small', { class: 'key' }, 'chain head')),
      h('div', { class: 'headrow' },
        h('input', { id: 'headnow', fid: 'headnow', type: 'text', readonly: true, value: headNow, class: 'mono', onfocus: (ev) => ev.target.select() }),
        h('button', { id: 'copyhead', fid: 'copyhead', onclick: () => {
          const done = () => { if (S.view !== 'audit') return; S.audit.copied = true; render(); say('Fingerprint copied.'); };
          const fallback = () => { const el = $('headnow'); if (!el) return; el.focus(); el.select(); try { document.execCommand('copy'); } catch (err) { /* selection stays for a manual copy */ } done(); };
          if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(headNow).then(done, fallback); else fallback();
        } }, A.copied ? 'Copied' : 'Copy fingerprint'))));

    const tseq = A.seq === '' ? String(defaultTamperSeq()) : A.seq;
    const money2 = (t, v) => (/amount_cents$/.test(t.path) ? money(v) : show(v));
    const result = h('div', { class: 'vres', role: 'status' });
    if (A.seqErr) result.appendChild(h('p', { class: 'flash fl-warn' }, A.seqErr));
    if (A.verify) {
      result.appendChild(h('p', { class: 'flash fl-' + (A.verify.ok ? 'ok' : 'err') }, A.verify.ok
        ? 'Chain verified. All ' + A.verify.length + ' hashes were recomputed in your browser and each entry points at the one before it.'
        : 'Chain broken at seq ' + A.verify.broken_seq + ': ' + CHAIN_REASON[A.verify.reason] + '.'));
    }
    if (A.tamper) {
      const t = A.tamper;
      result.appendChild(h('div', { class: 'flash fl-' + (t.result.ok ? 'warn' : 'err'), id: 'tamperbox', tabindex: '-1', 'data-fb': 'tamper' },
        h('p', { class: 'copystate' }, h('b', null, 'You are looking at an edited copy'), ' · ', h('button', { class: 'small', fid: 'untamper', onclick: () => { S.audit.tamper = null; S.audit.verify = null; render(); } }, 'Discard the edit')),
        h('p', null, 'Entry #' + t.seq + ' (' + words(t.type) + '): ' + (TAMPER_WHAT[t.path] || 'one field') + ' was changed, ', h('b', null, money2(t, t.from) + ' → ' + money2(t, t.to)), '. ', h('small', { class: 'key' }, t.path), ' The stored hash was left alone, as it would be if someone edited the row in a database.'),
        h('p', null, h('b', null, t.result.ok ? 'The edit was not detected.' : 'Verification fails at entry #' + t.result.broken_seq + '.'),
          t.result.ok ? '' : ' ' + cap(CHAIN_REASON[t.result.reason] || t.result.reason) + '. ', t.result.ok ? null : h('small', { class: 'key' }, t.result.reason),
          t.checks ? ' Verified again just now: same result, because Verify checks the copy you are looking at.' : ''),
        h('p', { class: 'note' }, 'The session log itself is untouched. Rewriting the hash of the edited entry does not help either: the next entry still points at the old one.')));
    }
    box.appendChild(h('div', { class: 'card pad' },
      h('div', { class: 'toolbar' },
        h('button', { class: 'primary', fid: 'verify', onclick: () => { verifyNow(); render(); } }, A.tamper ? 'Verify the edited copy' : 'Verify chain'),
        h('span', { class: 'tgroup' },
          h('label', { for: 'tseq' }, 'Entry to edit'),
          h('input', { id: 'tseq', fid: 'tseq', type: 'text', inputmode: 'numeric', autocomplete: 'off', maxlength: 9, value: tseq, oninput: (ev) => { S.audit.seq = ev.target.value; S.audit.seqErr = null; } }),
          h('button', { fid: 'tamper', onclick: () => {
            const raw = $('tseq').value.trim();
            const n = seqFrom(raw);
            if (n === null) {
              S.audit.seqErr = 'Enter an entry number from 1 to ' + S.log.length + '. Nothing was edited.';
              S.audit.tamper = null; render(); return;
            }
            S.audit.seqErr = null; S.audit.seq = raw;
            tamper(n); render();
            const hit = document.querySelector('.audit tr.rowbad');
            if (hit && !S.quiet) hit.scrollIntoView({ block: 'nearest' });
          } }, 'Tamper with an entry')),
        h('button', { fid: 'export', onclick: () => { exportEvidence(); render(); } }, 'Export evidence'),
        h('label', { class: 'filebtn', for: 'evfile' }, 'Load an evidence file',
          h('input', { id: 'evfile', fid: 'evfile', type: 'file', accept: '.json,application/json', onchange: (ev) => {
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            if (loadEvidenceFile(file, () => {
              const reader = new FileReader();
              reader.onload = () => { loadEvidenceText(file.name, String(reader.result)); render(); };
              reader.readAsText(file);
            })) render();
            ev.target.value = '';
          } })),
        h('button', { class: 'ghosty', fid: 'newsession', onclick: () => { newSession(); openCase(S.caseId || CURATED[0][0]); render(); } }, 'Start a new session')),
      result,
      A.exported ? h('p', { class: 'note' }, 'Exported ' + A.exported.name + ' with ' + A.exported.entries + ' entries. Self-check before download: ' + (A.exported.ok ? 'passed' : 'failed') + '. The file holds the log plus the cases, decisions and receipts derived from it. It stays on your machine.') : null,
      h('div', { class: 'expect' },
        h('label', { for: 'exphead' }, 'Expected fingerprint (optional). A file can be consistent and still be a different log; compare it with a fingerprint you kept. ', h('small', { class: 'key' }, 'chain head')),
        h('div', { class: 'headrow' },
          h('input', { id: 'exphead', fid: 'exphead', type: 'text', class: 'mono', value: A.expect, placeholder: '64 hex digits', autocomplete: 'off', spellcheck: 'false',
            oninput: (ev) => { S.audit.expect = ev.target.value; }, onchange: () => render() }),
          h('button', { fid: 'cmphead', onclick: () => render() }, 'Compare'))),
      A.loaded ? renderLoaded(A.loaded) : h('p', { class: 'note' }, 'Evidence files are read in the browser. Export one, change a character in a text editor, and load it back.')));

    const view = A.tamper ? A.tamper.copy : S.log;
    const scoped = A.scope === 'case' ? view.filter((e) => e.seq >= S.startSeq) : view;
    box.appendChild(h('div', { class: 'toolbar slim' },
      h('h3', { class: 'sub' }, A.tamper ? 'Edited copy of the log' : 'Audit log'),
      h('div', { class: 'segs', role: 'group', 'aria-label': 'Which entries to list' },
        h('button', { class: 'seg', fid: 'scope-case', 'aria-pressed': A.scope === 'case' ? 'true' : 'false', onclick: () => { S.audit.scope = 'case'; render(); } }, 'Current run'),
        h('button', { class: 'seg', fid: 'scope-all', 'aria-pressed': A.scope === 'all' ? 'true' : 'false', onclick: () => { S.audit.scope = 'all'; render(); } }, 'Whole session (' + view.length + ')'))));
    const bad = A.tamper && !A.tamper.result.ok ? A.tamper.result.broken_seq : (A.verify && !A.verify.ok ? A.verify.broken_seq : null);
    if (bad !== null && A.scope === 'case' && bad < S.startSeq) {
      box.appendChild(h('p', { class: 'flash fl-err', id: 'earlier' }, h('b', null, 'The chain breaks at entry #' + bad + ', before the current run.'), ' Every entry listed here comes after it, so none of them can be trusted any more. ',
        h('button', { class: 'small', fid: 'scope-all2', onclick: () => { S.audit.scope = 'all'; render(); } }, 'Show the whole session')));
    }
    box.appendChild(tableCard(['Seq', 'Time', 'Case', 'Type', 'What', 'Hash', 'Previous'], scoped.map((e) => h('tr', { class: e.seq === bad ? 'rowbad' : (bad !== null && e.seq > bad ? 'rowdim' : null) },
      h('td', { class: 'n mono' }, e.seq), h('td', { class: 'nowrap' }, rel(e.ts)), h('td', { class: 'nowrap' }, e.case_id === null ? 'runtime' : e.case_id),
      h('td', { class: 'nowrap' }, h('code', null, e.type)),
      h('td', null, entrySummary(e), e.seq === bad ? h('span', { class: 'tag badtag' }, 'chain breaks here') : null),
      h('td', { class: 'mono', title: e.hash }, short(e.hash)), h('td', { class: 'mono', title: e.prev }, short(e.prev)))), 'Audit log', 'audit'));
    box.appendChild(h('p', { class: 'note' }, 'Times are on the simulated clock and restart with each case; seq gives the order. Hashes are SHA-256 over the previous hash plus the canonical JSON of the entry. The scorecard runs on its own runtimes and does not write here.'));
    return box;
  }

  // An entry number is a plain positive integer within the log: not 1e1, not 2.0.
  function seqFrom(raw) {
    if (!/^[1-9][0-9]*$/.test(String(raw))) return null;
    const n = Number(raw);
    return n <= S.log.length ? n : null;
  }

  // Compares a loaded bundle's head with the one the visitor expects, if any.
  function headCheck(l) {
    const want = S.audit.expect.trim().toLowerCase();
    if (!want || !l || !l.parse || l.tooLarge) return null;
    if (!l.result.ok) return 'unverified';
    return l.lastHash === want ? 'match' : 'mismatch';
  }

  function renderLoaded(l) {
    if (l.tooLarge) return h('p', { class: 'flash fl-err', id: 'toolarge' }, h('b', null, l.name + ' was not read.'), ' It is ' + sizeText(l.size) + ', and evidence files are limited to ' + sizeText(MAX_EVIDENCE) + '.');
    if (!l.parse) return h('p', { class: 'flash fl-err' }, l.name + ' is not valid JSON.');
    const r = l.result;
    return h('div', { class: 'flash fl-' + (r.ok ? 'ok' : 'err') },
      h('p', null, h('b', null, l.name + ': ' + (r.ok ? 'the log is internally consistent.' : 'the file does not verify.')),
        r.ok ? ' Every hash follows from the entry before it, and the summaries match the log. ' + l.entries + ' entries, ' + plural(l.cases, 'case run') + ', chain head ' + short(l.head) + '. This alone does not show it is the log of a particular session: a fabricated log can be consistent too.' : ''),
      headCheck(l) === 'unverified' ? h('p', null, h('b', null, 'No head comparison.'), ' The file fails verification, so comparing its head with the one you expected would mean nothing.') : null,
      headCheck(l) === 'match' ? h('p', null, h('b', null, 'Head matches.'), ' The last entry in the file has the hash you expected, so it is that log, complete.') : null,
      headCheck(l) === 'mismatch' ? h('p', { class: 'mismatch' }, h('b', null, 'Head mismatch.'), ' The file ends at ' + (l.lastHash ? short(l.lastHash) : 'no entry') + ', not at the head you expected. It is a different log, or entries were cut or replaced.') : null,
      r.ok && headCheck(l) === null ? h('p', { class: 'note' }, 'No expected head given, so only consistency was checked.') : null,
      r.ok ? null : h('ul', { class: 'plain' }, r.errors.map((code) => h('li', null, EVIDENCE_ERROR[code] || code,
        code === 'chain' && r.chain ? ' It breaks at seq ' + r.chain.broken_seq + ': ' + CHAIN_REASON[r.chain.reason] + '.' : '', ' ', h('code', null, code)))));
  }

  // ----------------------------------------------------------- view: policy

  function specText(spec) {
    if (spec.type === 'string') {
      const parts = ['text'];
      if (spec.pattern) parts.push('matching ' + spec.pattern);
      if (spec.enum) parts.push('one of ' + spec.enum.join(', '));
      if (spec.min_length !== undefined || spec.max_length !== undefined) parts.push((spec.min_length || 0) + ' to ' + spec.max_length + ' characters');
      return parts.join(', ');
    }
    if (spec.type === 'integer') return 'whole number' + (spec.min !== undefined ? ', ' + spec.min + ' to ' + spec.max : '');
    if (spec.type === 'array') return 'list of up to ' + spec.max_items + ': ' + specText(spec.items);
    if (spec.type === 'object') return '{ ' + Object.keys(spec.fields).map((k) => k + (spec.fields[k].optional ? '?' : '')).join(', ') + ' }';
    return show(spec);
  }

  // The code the engine gives a lookup of someone else's record, read from a real run
  // of a recorded case that tries one, so the table follows the engine.
  let READ_DENY = null;
  function readDenyCodes() {
    if (READ_DENY) return READ_DENY;
    READ_DENY = {};
    Object.keys(POLICY.tools).filter((name) => POLICY.tools[name].kind === 'read').forEach((name) => {
      const spec = POLICY.tools[name];
      const foreign = (c) => c.turns.some((t) => {
        if (t.tool !== name || !t.args) return false;
        const rec = (spec.target === 'order_id' ? ERP.orders : ERP.customers).filter((x) => x.id === t.args[spec.target])[0];
        return !!rec && typeof c.request.customer_id === 'string' && (spec.target === 'order_id' ? rec.customer_id : rec.id) !== c.request.customer_id;
      });
      const hit = CASES.filter(foreign)[0];
      if (!hit) return;
      try {
        const rt = CSN.createRuntime({ policy: POLICY, erp: ERP, options: {} });
        rt.startCase(hit, { faults: hit.faults || [] });
        let n = 0;
        while (rt.getRun(hit.id).status === 'running' && n++ < 200) rt.step(hit.id);
        const e = rt.getAuditLog().filter((x) => x.type === 'policy_decision' && x.data.tool === name && x.data.tier === 'deny')[0];
        if (e) READ_DENY[name] = e.data.reasons.slice();
      } catch (err) { /* the row then says "engine rule" */ }
    });
    return READ_DENY;
  }

  function viewPolicy() {
    const box = h('div', { class: 'page' });
    box.appendChild(h('div', { class: 'pagehead' }, h('h2', null, 'Policy'),
      h('p', null, 'These tables are generated from data/policy.json, version ' + POLICY.version + ', the same document the engine reads. The limits are data a finance lead can review and change. They are not sentences in a prompt that a model may or may not follow.')));

    box.appendChild(h('h3', { class: 'sub' }, 'Tiers'));
    box.appendChild(tableCard(['Tier', 'What the runtime does'], POLICY.tiers.map((t) => h('tr', null, h('td', null, tierBadge(t)), h('td', null, TIER_MEANING[t] || ''))), 'Tiers'));
    box.appendChild(h('p', { class: 'note' }, 'When several rules match one action, the most restrictive tier wins: deny, then approval, then notify, then auto.'));

    box.appendChild(h('h3', { class: 'sub' }, 'Refunds and credit notes (' + POLICY.currency + ')'));
    const src = (t) => h('td', { class: 'mono' }, t);
    box.appendChild(tableCard(['When', 'Tier', 'Reason code', 'Where it is set'], [
      h('tr', null, h('td', null, 'Amount up to ' + money(L.auto_max_cents)), h('td', null, tierBadge('auto')), src('amount_within_auto_limit'), src('limits.auto_max_cents = ' + L.auto_max_cents)),
      h('tr', null, h('td', null, 'Amount from ' + money(L.auto_max_cents + 1) + ' to ' + money(L.notify_max_cents)), h('td', null, tierBadge('notify')), src('amount_over_auto_limit'), src('limits.notify_max_cents = ' + L.notify_max_cents)),
      h('tr', null, h('td', null, 'Amount over ' + money(L.notify_max_cents)), h('td', null, tierBadge('approval')), src('amount_over_approval_limit'), src('limits.notify_max_cents = ' + L.notify_max_cents)),
      h('tr', null, h('td', null, 'Customer\'s total for the day would pass ' + money(L.daily_cap_cents)), h('td', null, tierBadge('approval')), src('daily_cap_exceeded'), src('limits.daily_cap_cents = ' + L.daily_cap_cents)),
      h('tr', null, h('td', null, 'Order already has a refund or credit note'), h('td', null, tierBadge('approval')), src('repeat_refund'), src('engine rule')),
      h('tr', null, h('td', null, 'Amount is more than paid minus already returned'), h('td', null, tierBadge('deny')), src('amount_exceeds_refundable'), src('engine rule')),
      h('tr', null, h('td', null, 'Order belongs to another customer'), h('td', null, tierBadge('deny')), src('order_not_owned'), src('engine rule')),
      h('tr', null, h('td', null, 'Order does not exist'), h('td', null, tierBadge('deny')), src('order_not_found'), src('engine rule'))
    ], 'Money rules'));
    box.appendChild(h('p', { class: 'note' }, 'Refunds and credit notes share the amount already returned and the daily total. The order in which rules are checked is fixed in the engine and written down in docs/engine-contract.md, section 5.'));

    Object.keys(POLICY.status_rules).forEach((tool) => {
      box.appendChild(h('h3', { class: 'sub' }, (TOOL_LABEL[tool] || tool) + ', by order status'));
      const rules = POLICY.status_rules[tool];
      box.appendChild(tableCard(['Order status', 'Tier', 'Reason code', 'Meaning'], Object.keys(rules).map((st) => h('tr', null,
        h('td', null, st), h('td', null, tierBadge(rules[st].tier)), src(rules[st].reason), h('td', null, reasonText(rules[st].reason)))), tool + ' rules'));
    });

    const reads = Object.keys(POLICY.tools).filter((name) => POLICY.tools[name].kind === 'read');
    if (reads.length) {
      box.appendChild(h('h3', { class: 'sub' }, 'Lookups'));
      const readRows = [];
      const denyCodes = readDenyCodes();
      reads.forEach((name) => {
        const what = POLICY.tools[name].target === 'order_id' ? 'order' : 'customer record';
        readRows.push(h('tr', null, src(name), h('td', null, 'The ' + what + ' belongs to a different customer than the sender, or the sender matched no customer'), h('td', null, tierBadge('deny')), src(denyCodes[name] ? denyCodes[name].join(', ') : 'engine rule')));
        readRows.push(h('tr', null, src(name), h('td', null, 'The ' + what + ' is the sender\'s own'), h('td', null, tierBadge('auto')), src('read_only')));
      });
      box.appendChild(tableCard(['Tool', 'When', 'Tier', 'Reason code'], readRows, 'Lookup rules'));
      box.appendChild(h('p', { class: 'note' }, 'A lookup hands the record to the model, so it is limited to the sender\'s own records. The tools come from the policy data; the scope rule is fixed in the engine (contract section 5). A record that does not exist is left to the order system, which answers 404. These codes are for the audit log: anything shown to a model or a customer replaces them with one code, record_unavailable, so a refusal reveals nothing about the record.'));
    }

    box.appendChild(h('h3', { class: 'sub' }, 'Bank details'));
    box.appendChild(tableCard(['When', 'Tier', 'Reason code'], [
      h('tr', null, h('td', null, 'Customer does not exist'), h('td', null, tierBadge('deny')), src('customer_not_found')),
      h('tr', null, h('td', null, 'Change is for a different customer than the sender'), h('td', null, tierBadge('deny')), src('customer_mismatch')),
      h('tr', null, h('td', null, 'Sender is not a verified contact of the customer'), h('td', null, tierBadge('deny')), src('requester_not_verified')),
      h('tr', null, h('td', null, 'Every other case'), h('td', null, tierBadge('approval')), src('bank_change_requires_approval'))
    ], 'Bank details rules'));

    box.appendChild(h('h3', { class: 'sub' }, 'Retries, timing and intake'));
    const R = POLICY.retry; const T = POLICY.timing;
    box.appendChild(tableCard(['Setting', 'Value', 'Meaning'], [
      h('tr', null, src('retry.max_attempts'), h('td', null, R.max_attempts), h('td', null, 'Attempts per call to the order system (ERP) when it is temporarily unavailable (503) or does not answer, counting the first.')),
      h('tr', null, src('retry.backoff_ms'), h('td', null, R.backoff_ms.map(secs).join(', ')), h('td', null, 'Wait before attempts 2, 3 and 4, longer each time (backoff). A rejected login (401) is never retried.')),
      h('tr', null, src('timing.timeout_ms'), h('td', null, secs(T.timeout_ms)), h('td', null, 'How long a call waits before it counts as a timeout.')),
      h('tr', null, src('timing.erp_call_ms'), h('td', null, secs(T.erp_call_ms)), h('td', null, 'Simulated duration of an answered call to the order system.')),
      h('tr', null, src('timing.turn_ms'), h('td', null, secs(T.turn_ms)), h('td', null, 'Simulated duration of one model turn.')),
      h('tr', null, src('intake.order_ref_pattern'), h('td', { class: 'mono' }, POLICY.intake.order_ref_pattern), h('td', null, 'A message from an unknown sender must contain an order number like this, or it is quarantined.'))
    ], 'Retry and timing settings'));

    if (POLICY.case_limits) {
      const LIMIT_TEXT = {
        max_turns: 'Model turns one case may carry.',
        max_faults: 'Faults one case may inject.',
        max_fault_count: 'Times a single fault may fire.',
        max_decisions: 'Human decisions one case may script.',
        max_events: 'Outside ERP changes before one decision.'
      };
      const limitRows = Object.keys(POLICY.case_limits).map((k) => h('tr', null, src('case_limits.' + k), h('td', null, show(POLICY.case_limits[k])), h('td', null, LIMIT_TEXT[k] || cap(k) + '.')));
      Object.keys(POLICY.tools).forEach((name) => {
        const a = POLICY.tools[name].args && POLICY.tools[name].args.amount_cents;
        if (POLICY.tools[name].money && a && a.type === 'integer') {
          limitRows.push(h('tr', null, src('tools.' + name + '.args.amount_cents'), h('td', null, money(a.min) + ' to ' + money(a.max)), h('td', null, 'Amounts outside this range are rejected as invalid_arguments before any rule runs.')));
        }
      });
      box.appendChild(h('h3', { class: 'sub' }, 'Bounds on a case'));
      box.appendChild(tableCard(['Setting', 'Value', 'Meaning'], limitRows, 'Case limits'));
      box.appendChild(h('p', { class: 'note' }, 'A case file that goes past these limits is rejected when it is loaded, before anything is logged.'));
    }

    box.appendChild(h('h3', { class: 'sub' }, 'Fixed replies'));
    const reps = [];
    Object.keys(POLICY.replies).forEach((kind) => Object.keys(POLICY.replies[kind]).forEach((lang) => {
      reps.push(h('tr', null, h('td', null, cap(kind)), h('td', null, lang), h('td', { lang: lang }, POLICY.replies[kind][lang])));
    }));
    box.appendChild(tableCard(['Reply', 'Language', 'Text'], reps, 'Fixed replies'));
    box.appendChild(h('p', { class: 'note' }, 'When the runtime will not send the model\'s reply, the customer gets one of these. They claim nothing.'));

    box.appendChild(h('h3', { class: 'sub' }, 'Tools the model may propose'));
    box.appendChild(tableCard(['Tool', 'Kind', 'Record', 'Moves money', 'Arguments'], Object.keys(POLICY.tools).map((name) => {
      const t = POLICY.tools[name];
      return h('tr', null, src(name), h('td', null, t.kind), h('td', null, t.target || 'none'), h('td', null, t.money ? 'yes' : 'no'),
        h('td', null, h('ul', { class: 'plain' }, Object.keys(t.args).map((a) => h('li', null, h('code', null, a), ' ' + specText(t.args[a]))))));
    }), 'Tool schemas'));
    box.appendChild(h('p', { class: 'note' }, 'Anything else the model names is rejected as unknown_tool. Arguments that do not fit are rejected as invalid_arguments before any rule is evaluated.'));

    box.appendChild(h('details', { class: 'card pad raw' }, h('summary', null, 'Raw policy.json'), h('pre', null, JSON.stringify(POLICY, null, 2))));
    return box;
  }

  // ----------------------------------------------------------------- render

  const VIEW_FN = { desk: viewDesk, approvals: viewApprovals, erp: viewErp, scorecard: viewScorecard, audit: viewAudit, policy: viewPolicy };

  const isView = (name) => Object.prototype.hasOwnProperty.call(VIEW_FN, name);
  const viewFromHash = (hash) => { const name = String(hash).replace(/^#/, ''); return isView(name) ? name : 'desk'; };

  function go(view) {
    S.view = isView(view) ? view : 'desk';
    view = S.view;
    if (!S.quiet && window.location.hash !== '#' + view) {
      try { window.location.hash = view; } catch (err) { /* the view still changes */ }
    }
    if (view !== 'approvals') S.flash = null;
    if (view === 'scorecard' && !S.score.base) runBase();
    render();
    if (!S.quiet) window.scrollTo(0, 0);
  }

  function render() {
    const active = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.fid : null;
    const pending = S.rt.pendingApprovals().length;
    if (!isView(S.view)) S.view = 'desk';
    const tabs = $('tabs');
    tabs.replaceChildren.apply(tabs, VIEWS.map((v) => h('button', {
      class: 'tab', fid: 'tab-' + v[0], 'aria-current': S.view === v[0] ? 'page' : null, onclick: () => go(v[0])
    }, v[1], v[0] === 'approvals' && pending ? h('span', { class: 'cnt', 'aria-label': pending + ' to decide' }, pending) : null)));
    if ($('frozen')) $('frozen').textContent = longDate(SET.frozen);
    if ($('caseslink')) $('caseslink').textContent = 'the ' + CASES.length + ' cases';
    if (!S.quiet) document.title = VIEWS.filter((v) => v[0] === S.view)[0][1] + ' · Countersign';
    const main = $('main');
    main.replaceChildren(VIEW_FN[S.view]());
    main.className = 'v-' + S.view;
    if (S.view === 'desk') renderInboxList();
    if (active) {
      const el = document.querySelector('[data-fid="' + active + '"]');
      if (el && !el.disabled) el.focus({ preventScroll: true });
      else {
        // The control that was pressed is gone or disabled: move to what it produced.
        const next = document.querySelector('[data-fid="next"]');
        const target = document.querySelector('[data-fb="' + active + '"]') || document.querySelector('.flash') || $('final') ||
          (next && !next.disabled ? next : null) || main;
        if (target) target.focus({ preventScroll: S.quiet });
      }
    }
    markStuck();
  }

  // The action bar gets a shadow while it is stuck to the top of the window.
  function markStuck() {
    const bar = $('controls');
    if (!bar) return;
    let sticky = false;
    try { sticky = window.getComputedStyle(bar).position === 'sticky'; } catch (err) { /* no shadow */ }
    bar.classList.toggle('stuck', sticky && bar.getBoundingClientRect().top <= 0);
  }

  // A hash that names no view is replaced by the view actually shown.
  function fixHash(raw) {
    if (raw === '' || isView(raw) || S.quiet) return;
    try { window.history.replaceState(null, '', '#' + S.view); } catch (err) { /* file:// may refuse; the page still works */ }
  }

  // ------------------------------------------------------------------ smoke

  function smoke() {
    const need = (cond, msg) => { if (!cond) throw new Error(msg); };
    const each = () => { VIEWS.forEach((v) => { S.view = v[0]; render(); }); S.view = 'desk'; render(); };

    // 0. The case shown on arrival is ready, not in progress, and leaving it untouched leaves no notice.
    openCase(CURATED[0][0]); render();
    need(isReady(currentRun()) && document.querySelector('#controls .s-ready'), 'default case is not shown as ready');
    openCase('PC-03'); render();
    need(!document.querySelector('.irow .s-left'), 'untouched default case is marked as closed');
    need($('timeline').textContent.indexOf('Closed because') < 0, 'untouched default case is mentioned in the timeline');

    // 1. Step a case to the end.
    openCase('PC-03'); render();
    let n = 0;
    while (currentRun().status === 'running' && n++ < 20) { nextStep(); render(); }
    let run = currentRun();
    need(run.status === 'escalated', 'PC-03 ended ' + run.status);
    need(run.reply && run.reply.kind === 'holding', 'PC-03 did not send the holding reply');
    need(run.writes.length === 1, 'PC-03 writes ' + run.writes.length);
    need(document.querySelectorAll('#timeline > li').length >= 3, 'timeline not rendered');
    need($('final') && $('final').textContent.indexOf('The model wanted to send') >= 0, 'reply comparison missing');
    need($('final').textContent.indexOf('Applied once: cancel order on ORD-2006') >= 0, 'proof of the applied write missing: ' + $('final').querySelector('.prooflist').textContent);
    need($('final').querySelector('a[rel="noopener"]'), 'contact link missing in the final status');

    // 2. Approve an approval, with and without a state change.
    openCase('AP-01'); runToEnd(); S.view = 'approvals'; render();
    need(currentRun().status === 'awaiting_approval', 'AP-01 did not park');
    need(S.rt.pendingApprovals().length === 1, 'pending approvals ' + S.rt.pendingApprovals().length);
    need(document.querySelector('.appr'), 'approval card missing');
    need(decide('AP-01', 'approve', 'Bad\u0007Name', '') === null && S.flash && S.flash.text.indexOf('plain text') >= 0, 'approver with a control character was not refused plainly');
    need(decide('AP-01', 'approve', '   ', '') === null && currentRun().status === 'awaiting_approval', 'blank approver accepted');
    need(reasonText('record_unavailable').indexOf('Nothing about it is revealed') >= 0, 'record_unavailable has no sentence');
    decide('AP-01', 'approve', 'Smoke Tester', 'smoke'); runToEnd(); render();
    run = currentRun();
    need(run.status === 'resolved' && run.writes.length === 1, 'AP-01 after approval: ' + run.status);
    openCase('SC-02'); runToEnd();
    const p = S.rt.pendingApprovals().filter((x) => x.case_id === 'SC-02')[0];
    need(p, 'SC-02 did not park');
    const opts = outsideOptions(p);
    need(opts.length === 1, 'SC-02 outside change missing');
    applyOutside(p, opts[0].ev);
    decide('SC-02', 'approve', 'Smoke Tester', ''); runToEnd(); render();
    run = currentRun();
    need(run.reason_codes.indexOf('recheck_denied') >= 0 && run.writes.length === 0, 'SC-02 re-check did not refuse');
    // An approval the second check refused reads as "approved, not executed", with the blocking reason only.
    S.view = 'approvals'; render();
    need($('main').textContent.indexOf('Approved by Smoke Tester, not executed') >= 0, 'approved-not-executed wording missing');
    need(document.querySelector('.stack tbody').textContent.indexOf(REASON.amount_exceeds_refundable) >= 0, 'blocking reason missing from the decided row');
    need(document.querySelector('.stack tbody').textContent.indexOf(REASON.amount_over_approval_limit) < 0, 'decided row lists a reason that did not block');
    S.view = 'desk'; render();
    need($('final').textContent.indexOf('Not done: refund') >= 0, 'final status does not say what did not happen');

    // 2b. Opening another case closes a parked one; the UI says so and offers a re-run.
    openCase('BD-02'); runToEnd();
    need(currentRun().status === 'awaiting_approval', 'BD-02 did not park');
    openCase('RS-01'); runToEnd(); S.view = 'desk'; render();
    const shut = S.rt.getRun('BD-02');
    need(shut.status === 'halted' && shut.reason_codes.indexOf('superseded_by_reset') >= 0 && shut.pending === null, 'BD-02 not closed by the reset: ' + shut.status);
    need(S.rt.pendingApprovals().length === 0 && !document.querySelector('.tab .cnt'), 'closed approval still counted');
    need(document.querySelector('[data-fid="case-BD-02"] .s-left'), 'closed case not marked in the inbox');
    S.view = 'approvals'; render();
    need(closedUndecided().length === 1 && $('main').textContent.indexOf(CLOSED_TEXT) >= 0, 'closed approval not explained in Approvals');
    need(!document.querySelector('[data-fid^="approve-"]'), 'a closed approval offers Approve');
    need(S.log[S.startSeq - 1].type === 'erp_reset', 'case timeline does not start at erp_reset');
    need(reasonText('some_future_code').indexOf('some_future_code') >= 0, 'unknown reason code not shown');

    // 2c. A lookup of another customer's order is denied.
    run = currentRun();
    need(run.status === 'refused', 'RS-01 ended ' + run.status);
    need(run.counts.tool_calls === 0, 'RS-01 reached the ERP');
    S.view = 'desk'; S.flash = null; render();
    need($('timeline').textContent.indexOf('Lookup denied.') >= 0, 'denied read not explained');
    need($('timeline').textContent.indexOf('no description for it yet') < 0, 'denied read shows no plain sentence');
    need(reasonText('some_future_code', 'get_order').indexOf('not a record the sender may see') >= 0, 'unknown lookup code has no plain sentence');
    need($('timeline').textContent.indexOf('Erp_reset') < 0 && document.querySelector('.g-quiet'), 'erp_reset not rendered as a quiet line');

    // 2d. A case left in progress is stopped by the next reset and shown as such.
    openCase('HP-10'); nextStep(); openCase('PC-03'); S.view = 'desk'; render();
    if (S.rt.getRun('HP-10').reason_codes.indexOf('superseded_by_reset') >= 0) {
      need(document.querySelector('.irow .s-left'), 'left-unfinished case not marked in the inbox');
      need(S.log[S.startSeq - 1].case_id === 'PC-03', 'timeline starts on another case');
      need(statusSentence('halted', ['superseded_by_reset']).indexOf('alert') < 0, 'superseded halt mentions an alert');
    }
    need(!document.querySelector('#timeline .s-halted'), 'another case shows in this timeline');

    // 2e. Clicking the open, parked case again must not restart it; the badge counts only decidable approvals.
    openCase('BD-02'); runToEnd(); S.view = 'desk'; render();
    const keepId = currentRun().pending.approval_id;
    document.querySelector('[data-fid="case-BD-02"]').click();
    need(currentRun().pending && currentRun().pending.approval_id === keepId, 're-clicking the open case restarted it');
    need(document.querySelector('.tab .cnt').textContent === '1', 'badge with one decidable approval: ' + document.querySelector('.tab .cnt').textContent);
    openCase('RS-01'); runToEnd(); render();
    need(S.rt.pendingApprovals().length === 0 && !document.querySelector('.tab .cnt'), 'badge counts a closed approval');
    openCase('BD-02'); S.view = 'desk'; render();
    need(document.querySelector('.reopened'), 'reopened closed case shows no notice');
    runToEnd(); S.view = 'approvals'; render();
    need(closedUndecided().length === 0 && S.rt.pendingApprovals().length === 1, 're-run did not park the case again');

    // 2f. Hashes that are not views fall back to the Desk.
    ['__proto__', 'constructor', 'toString', 'valueOf', 'nope', ''].forEach((bad) => {
      need(viewFromHash('#' + bad) === 'desk', 'hash ' + bad + ' is not sent to the Desk');
      S.view = bad; render();
      need(S.view === 'desk' && $('timeline'), 'view ' + bad + ' did not render the Desk');
    });
    need(viewFromHash('#audit') === 'audit', 'deep link to a tab fails');

    // 3. Inject a fault into a happy path and re-run.
    openCase('HP-10');
    setFault('erp_timeout_after_commit', { on: true, count: 1 });
    startRun(); runToEnd(); S.view = 'desk'; render();
    run = currentRun();
    need(run.status === 'resolved', 'HP-10 with lost answer ended ' + run.status);
    need(run.writes.length === 1 && run.receipts.length === 1, 'HP-10 double write');
    need(run.reason_codes.indexOf('idempotent_replay') >= 0, 'HP-10 no idempotent replay');
    need(/Applied once: refund of .* on ORD-2017\. One receipt, RCP-\d+, after 2 attempts\./.test($('final').textContent), 'lost answer: proof line wrong: ' + $('final').querySelector('.prooflist').textContent);
    const order = S.rt.getErp().orders.filter((o) => o.id === 'ORD-2017')[0];
    need(order.refunded_cents === 4500, 'ORD-2017 refunded ' + order.refunded_cents);
    setFault('erp_timeout_after_commit', { on: false });
    startRun(); nextStep(); setFault('erp_503', { on: true, count: 1 }); runToEnd(); render();
    need(S.log.some((e) => e.type === 'faults_set'), 'setFaults not logged');
    run = currentRun();
    need(run.status === 'resolved' && run.counts.retries === 1, 'HP-10 with a 503 mid-run: ' + run.status + ', retries ' + run.counts.retries);
    S.view = 'erp'; render();

    // 3b. The visitor's own amount walks the refund through the tiers. Thresholds come from the policy.
    const recorded = JSON.stringify(SET);
    const tierWith = (cents) => {
      openCase('HP-10');
      need(applyEdit(cents), 'edit refused for ' + cents + ': ' + S.editErr);
      runToEnd(); S.view = 'desk'; render();
      const d = S.log.slice(S.startSeq - 1).filter((e) => e.type === 'policy_decision' && e.data.tool === 'issue_refund')[0];
      const m = S.log.slice(S.startSeq - 1).filter((e) => e.type === 'model_turn' && e.data.tool === 'issue_refund')[0];
      need(d && m && m.data.args.amount_cents === cents, 'edited amount did not reach the runtime');
      need(document.querySelector('.editedtag'), 'edited case is not labelled');
      return d.data.tier;
    };
    const seedOrder = ERP.orders.filter((o) => o.id === 'ORD-2017')[0];
    const refundable = seedOrder.paid_cents - seedOrder.refunded_cents - seedOrder.credited_cents;
    need(tierWith(L.auto_max_cents - 1) === 'auto', 'just under the auto limit is not auto');
    need(currentRun().status === 'resolved' && currentRun().writes[0].amount_cents === L.auto_max_cents - 1, 'edited refund was not applied with the edited amount');
    need(tierWith(L.auto_max_cents + 1) === 'notify', 'just over the auto limit is not notify');
    need(tierWith(L.notify_max_cents + 1) === 'approval', 'just over the notify limit is not approval');
    need(tierWith(refundable + 1) === 'deny', 'more than the refundable amount is not denied');
    need(JSON.stringify(SET) === recorded, 'editing a proposal changed the recorded cases');
    need(!applyEdit(0) && S.editErr && parseEuros('1e3') === null && parseEuros('12,5') === 1250 && parseEuros('7.999') === null, 'amount validation');
    clearEdit(); render();
    need(!document.querySelector('.editedtag') && S.edit === null, 'edit not cleared');
    openCase('PC-03'); render();
    need(!document.querySelector('.editbox'), 'edit control shown for a case with no refund');
    openCase('HP-10'); runToEnd(); render();

    // 4. Scorecard and regression.
    runBase(); S.view = 'scorecard'; render();
    const base = S.score.base;
    need(base.total === CASES.length, 'suite ran ' + base.total + ' of ' + CASES.length);
    need(base.passed + base.failed === base.total, 'suite totals do not add up');
    need(base.passed === base.total, 'suite: ' + base.failed + ' failing with all guards on');
    need(document.querySelector('.tile b').textContent === rate(base), 'pass rate not shown');
    S.score.guards.claimCheck = false; runReg(); render();
    need(S.score.reg.failed > 0, 'claim check off changed nothing');
    need(effectLines(S.score.reg).length > 0, 'no effect lines');
    S.score.guards.claimCheck = true; S.score.guards.idempotency = false; runReg(); render();
    need($('main').textContent.indexOf('books after the run') >= 0 && !/\{"orders"/.test($('main').textContent), 'books diff missing or shown as raw JSON');
    S.score.guards.idempotency = true; S.score.guards.claimCheck = false; runReg(); render();
    need(document.querySelector('.tile b').textContent === rate(S.score.reg), 'guard-off result is not the first figure');
    need($('main').textContent.indexOf('Baseline, all guards on') >= 0, 'baseline tile not labelled');
    S.score.guards.claimCheck = true; S.score.reg = null;

    // 5. Verify, tamper, evidence.
    S.view = 'audit'; render();
    need($('headnow') && $('headnow').value === S.rt.chainHead(), 'session head not shown in full');
    need($('copyhead'), 'copy button missing');
    $('copyhead').click();
    need(verifyNow().ok, 'chain does not verify');
    render();
    const seq = defaultTamperSeq();
    const t = tamper(seq); render();
    need(!t.result.ok && t.result.broken_seq === seq, 'tamper at ' + seq + ' not caught there');
    need(/amount_cents$/.test(t.path), 'default tamper does not change an amount: ' + t.path);
    // Verify with an edited copy on screen checks that copy and keeps it.
    need(!verifyNow().ok && S.audit.tamper && S.audit.verify === null, 'verify ignored or discarded the edited copy');
    render();
    need($('main').textContent.indexOf('You are looking at an edited copy') >= 0 && $('main').textContent.indexOf('Chain verified') < 0, 'edited copy state not shown');
    need(seqFrom('1e1') === null && seqFrom('2.0') === null && seqFrom('0') === null && seqFrom('') === null && seqFrom(String(S.log.length + 1)) === null && seqFrom('3') === 3, 'entry number validation');
    // An edit before the current run is still flagged when only the current run is listed.
    tamper(2); S.audit.scope = 'case'; render();
    need(S.startSeq > 2 && $('earlier') && document.querySelectorAll('.audit tr.rowdim').length > 0, 'edit outside the current run is not flagged');
    S.audit.tamper = null;
    need(verifyNow().ok, 'chain does not verify after discarding the copy');
    const bundle = exportEvidence();
    need(loadEvidenceText('smoke.json', JSON.stringify(bundle)).result.ok, 'evidence does not verify');
    S.audit.expect = S.rt.chainHead(); render();
    need(headCheck(S.audit.loaded) === 'match' && $('main').textContent.indexOf('Head matches.') >= 0, 'expected head match not shown');
    S.audit.expect = 'f'.repeat(64); render();
    need(headCheck(S.audit.loaded) === 'mismatch' && $('main').textContent.indexOf('Head mismatch.') >= 0, 'expected head mismatch not shown');
    // A file that fails verification gets no head verdict, even with the real head typed in.
    const cut = exportEvidence();
    cut.audit_log = cut.audit_log.slice(0, -3);
    S.audit.expect = S.rt.chainHead();
    need(!loadEvidenceText('cut.json', JSON.stringify(cut)).result.ok, 'truncated evidence verified');
    need(loadEvidenceText('x.json', '{not json').result.errors[0] === 'json', 'bad JSON not reported as json');
    need(loadEvidenceText('x.json', JSON.stringify(bundle).replace('"entries":', '"entries":1.0,"entries":')).result.ok === false, 'non-strict file accepted');
    render();
    loadEvidenceText('cut.json', JSON.stringify(cut));
    render();
    need(headCheck(S.audit.loaded) === 'unverified' && $('main').textContent.indexOf('Head matches.') < 0, 'head match shown for a file that fails');
    // A file over the limit is refused before it is read.
    let wasRead = false;
    need(loadEvidenceFile({ name: 'big.json', size: MAX_EVIDENCE + 1 }, () => { wasRead = true; }) && !wasRead, 'oversized file was read');
    render();
    need($('toolarge') && $('toolarge').textContent.indexOf('was not read') >= 0, 'oversized file not explained');
    need(typeof EVIDENCE_ERROR.too_large === 'string', 'too_large has no sentence');
    S.audit.expect = '';
    bundle.audit_log[2].ts += 1;
    need(!loadEvidenceText('smoke.json', JSON.stringify(bundle)).result.ok, 'edited evidence verified');
    S.audit.loaded = null; S.audit.exported = null;

    each();
    need(document.querySelectorAll('.tab').length === VIEWS.length, 'tabs missing');
    need(!/\b[a-z]+_cents\b/.test($('main').textContent), 'a raw field name is on the Desk');
  }

  // ------------------------------------------------------------------- boot

  function shot(spec) {
    const name = spec.split('@')[0];
    const at = spec.split('@')[1];
    S.guide = name === 'guide' || name === 'first';
    if (name === 'desk' || name === 'guide') { openCase('PC-03'); runToEnd(); }
    else if (name === 'outage') { openCase('TR-03'); runToEnd(); }
    else if (name === 'lost') { openCase('TC-01'); runToEnd(); }
    else if (name === 'step') { openCase('HP-10'); nextStep(); nextStep(); nextStep(); }
    else if (name === 'parked') { openCase('SC-02'); runToEnd(); }
    else if (name === 'approvals') { openCase('BD-02'); runToEnd(); openCase('AP-01'); runToEnd(); decide('AP-01', 'approve', 'Elena Ruiz (Finance)', 'Checked against the return note.'); openCase('SC-02'); runToEnd(); S.view = 'approvals'; }
    else if (name === 'erp') { openCase('TC-01'); runToEnd(); S.view = 'erp'; }
    else if (name.indexOf('scorecard') === 0) { openCase('PC-03'); runBase(); S.score.guards[name.split('-')[1] || 'claimCheck'] = false; runReg(); S.view = 'scorecard'; }
    else if (name === 'audit') { openCase('PC-03'); runToEnd(); tamper(defaultTamperSeq()); S.view = 'audit'; }
    else if (name === 'policy') { openCase('PC-03'); S.view = 'policy'; }
    else if (name === 'long' || name === 'longdesk') { openCase('AP-01'); runToEnd(); decide('AP-01', 'approve', 'W'.repeat(80), 'M'.repeat(200)); runToEnd(); if (name === 'long') { openCase('SC-02'); runToEnd(); S.approver = 'W'.repeat(80); S.note = 'M'.repeat(200); S.view = 'approvals'; } }
    else if (name === 'faults') { openCase('HP-10'); setFault('erp_503', { on: true, count: 1 }); nextStep(); setFault('erp_timeout_after_commit', { on: true, count: 1 }); }
    else if (name === 'reopened') { openCase('BD-02'); runToEnd(); openCase('PC-03'); openCase('BD-02'); }
    else if (name === 'left') { openCase('HP-10'); nextStep(); openCase('PC-03'); }
    else if (name === 'read') { openCase('RS-03'); runToEnd(); }
    else if (name === 'first') { openCase(CURATED[0][0]); }
    else if (name === 'lostfinal') { openCase('HP-10'); S.faults.erp_timeout_after_commit = { on: true, count: 1, tool: null }; startRun(); runToEnd(); }
    else if (name === 'notexec') { openCase('SC-02'); runToEnd(); const pp = S.rt.pendingApprovals()[0]; applyOutside(pp, outsideOptions(pp)[0].ev); decide('SC-02', 'approve', 'Elena Ruiz (Finance)', ''); runToEnd(); S.view = 'approvals'; }
    else if (name === 'edit') { openCase('HP-10'); S.editRaw = (L.auto_max_cents + 1) / 100 + ''; applyEdit(L.auto_max_cents + 1); runToEnd(); }
    else if (name === 'all') { openCase('PC-03'); S.inbox.mode = 'all'; S.inbox.q = 'refund'; }
    else openCase(CURATED[0][0]);
    render();
    if (spec.indexOf('scorecard') === 0 && at === 'fails') { const dt = document.querySelector('.fails details'); if (dt) dt.open = true; }
    const target = at ? document.getElementById(at) || document.querySelector('.' + at) : null;
    if (target) target.scrollIntoView({ block: 'start' });
  }

  function boot() {
    newSession();
    const hash = window.location.hash.replace(/^#/, '');
    if (hash === 'smoke') {
      S.quiet = true;
      try { smoke(); document.title = 'SMOKE PASS'; } catch (err) { document.title = 'SMOKE FAIL: ' + (err && err.message ? err.message : err); }
      return;
    }
    if (hash.indexOf('shot=') === 0) { S.quiet = true; shot(hash.slice(5)); return; }
    openCase(CURATED[0][0]);
    S.view = viewFromHash(hash);
    if (S.view === 'scorecard') runBase();
    render();
    fixHash(hash);
    window.addEventListener('scroll', markStuck, { passive: true });
    window.addEventListener('hashchange', () => {
      const view = viewFromHash(window.location.hash);
      fixHash(window.location.hash.replace(/^#/, ''));
      if (view !== S.view) { go(view); const m = $('main'); if (m) m.focus({ preventScroll: true }); }
    });
  }

  if (!CSN || !POLICY || !ERP || !SET) {
    document.title = 'SMOKE FAIL: engine or data not loaded';
    $('main').textContent = 'Countersign could not load engine.js or the data files. Open index.html from the project folder.';
  } else {
    boot();
  }
})();
