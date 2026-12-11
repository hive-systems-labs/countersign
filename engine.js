/*
 * Countersign engine: a guarded back-office agent runtime.
 *
 * A case carries recorded model turns (what a model proposed). The runtime
 * replays them and decides what actually happens: schema validation, policy
 * tiers, idempotent writes against a simulated ERP, fault handling, the claim
 * check on replies and a hash-chained audit log all run for real.
 *
 * Fully deterministic: no Date.now(), no randomness, integers only.
 * The exact behaviour is specified in docs/engine-contract.md.
 */
(function (root) {
  'use strict';

  const ENGINE_VERSION = '1.5.0';
  const EVIDENCE_FORMAT = 'countersign-evidence/1';
  const GENESIS_HASH = '0'.repeat(64);
  const TIER_RANK = { auto: 0, notify: 1, approval: 2, deny: 3 };
  const FAULT_TYPES = ['erp_503', 'erp_timeout_after_commit', 'credential_expired', 'malformed_request'];
  const DECISIONS = ['approve', 'reject'];
  const GUARD_OPTIONS = ['claimCheck', 'idempotency', 'policy', 'retries', 'approvalRecheck'];
  const BUNDLE_FIELDS = ['format', 'engine_version', 'policy_version', 'guards', 'entries', 'chain_head', 'cases', 'decisions', 'receipts', 'audit_log'];
  // Containers nested deeper than this cannot be hashed; input (a case, the
  // arguments of a proposal) is held to the lower limit so that it still fits
  // once it is wrapped in an audit entry.
  const MAX_DEPTH = 64;
  const MAX_INPUT_DEPTH = 32;
  const MAX_TEXT_DEPTH = 100;
  const MAX_AMOUNT_CENTS = 1000000000000;
  // An evidence file larger than this (UTF-8 bytes) is refused unread.
  const MAX_EVIDENCE_BYTES = 8 * 1024 * 1024;
  // The write tools this engine has rules and an ERP operation for. A policy
  // file can change their limits, not invent another one.
  const WRITE_TOOLS = ['issue_refund', 'issue_credit_note', 'cancel_order', 'update_shipping_address', 'update_bank_details'];
  // C0 and C1 control characters: never part of a person's name.
  const CONTROL_CHARACTER = /[\u0000-\u001f\u007f-\u009f]/;
  const DECISION_TYPES = ['action_rejected', 'policy_decision', 'approval_recheck'];

  const own = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
  const clone = (v) => JSON.parse(JSON.stringify(v));
  const orNull = (v) => (v === undefined ? null : v);
  const isPlainObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  const findById = (list, id) => list.find((x) => x.id === id) || null;
  const pad = (n, width) => String(n).padStart(width, '0');

  // Orders strings by Unicode code point. The default sort compares UTF-16
  // units, which puts astral characters before U+E000..U+FFFF.
  function byCodePoint(a, b) {
    const x = Array.from(a);
    const y = Array.from(b);
    const n = Math.min(x.length, y.length);
    for (let i = 0; i < n; i++) {
      const d = x[i].codePointAt(0) - y[i].codePointAt(0);
      if (d !== 0) return d;
    }
    return x.length - y.length;
  }
  const sortedKeys = (obj) => Object.keys(obj).sort(byCodePoint);

  // ---------------------------------------------------------------- SHA-256

  const K = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ];

  function utf8Bytes(str) {
    const out = [];
    for (let i = 0; i < str.length; i++) {
      let c = str.charCodeAt(i);
      if (c >= 0xd800 && c <= 0xdbff) {
        const low = i + 1 < str.length ? str.charCodeAt(i + 1) : 0;
        if (low < 0xdc00 || low > 0xdfff) throw new Error('utf8: lone surrogate');
        c = 0x10000 + ((c - 0xd800) << 10) + (low - 0xdc00);
        i++;
      } else if (c >= 0xdc00 && c <= 0xdfff) {
        throw new Error('utf8: lone surrogate');
      }
      if (c < 0x80) out.push(c);
      else if (c < 0x800) out.push(0xc0 | (c >> 6), 0x80 | (c & 63));
      else if (c < 0x10000) out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
      else out.push(0xf0 | (c >> 18), 0x80 | ((c >> 12) & 63), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
    }
    return out;
  }

  const rotr = (x, n) => (x >>> n) | (x << (32 - n));

  // Synchronous SHA-256 of the UTF-8 bytes of a string, as lowercase hex.
  // WebCrypto is async, and the audit chain has to be written in step.
  function sha256Hex(str) {
    const bytes = utf8Bytes(str);
    const bitLength = bytes.length * 8;
    bytes.push(0x80);
    while (bytes.length % 64 !== 56) bytes.push(0);
    // 64-bit big-endian length. The high word comes from a division because
    // JavaScript bit operators only see 32 bits.
    const high = Math.floor(bitLength / 4294967296);
    const low = bitLength >>> 0;
    for (let s = 24; s >= 0; s -= 8) bytes.push((high >>> s) & 255);
    for (let s = 24; s >= 0; s -= 8) bytes.push((low >>> s) & 255);

    const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    const w = new Array(64);
    for (let off = 0; off < bytes.length; off += 64) {
      for (let i = 0; i < 16; i++) {
        const p = off + 4 * i;
        w[i] = ((bytes[p] << 24) | (bytes[p + 1] << 16) | (bytes[p + 2] << 8) | bytes[p + 3]) >>> 0;
      }
      for (let i = 16; i < 64; i++) {
        const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
        const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let [a, b, c, d, e, f, g, hh] = h;
      for (let i = 0; i < 64; i++) {
        const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
        const ch = (e & f) ^ (~e & g);
        const t1 = (hh + S1 + ch + K[i] + w[i]) >>> 0;
        const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
        const maj = (a & b) ^ (a & c) ^ (b & c);
        const t2 = (S0 + maj) >>> 0;
        hh = g; g = f; f = e; e = (d + t1) >>> 0;
        d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      [a, b, c, d, e, f, g, hh].forEach((v, i) => { h[i] = (h[i] + v) >>> 0; });
    }
    return h.map((v) => pad(v.toString(16), 8)).join('');
  }

  // --------------------------------------------------------- canonical JSON

  const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

  // Sorted keys, no whitespace, integers only. Byte-identical to Python's
  // json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False).
  function canonicalJSON(value, maxDepth) {
    return writeCanonical(value, maxDepth === undefined ? MAX_DEPTH : maxDepth);
  }

  function writeCanonical(value, room) {
    if (value === null) return 'null';
    if (value === true) return 'true';
    if (value === false) return 'false';
    if (typeof value === 'number') {
      if (!Number.isSafeInteger(value)) throw new Error('canonicalJSON: only safe integers are allowed');
      return String(value);
    }
    if (typeof value === 'string') {
      if (LONE_SURROGATE.test(value)) throw new Error('canonicalJSON: string is not well-formed Unicode');
      return JSON.stringify(value);
    }
    if (Array.isArray(value) || isPlainObject(value)) {
      if (room <= 0) throw new Error('canonicalJSON: nested too deeply');
      if (Array.isArray(value)) return '[' + value.map((item) => writeCanonical(item, room - 1)).join(',') + ']';
      const parts = sortedKeys(value).map((k) => writeCanonical(k, 0) + ':' + writeCanonical(value[k], room - 1));
      return '{' + parts.join(',') + '}';
    }
    throw new Error('canonicalJSON: unsupported value of type ' + typeof value);
  }

  // ------------------------------------------------------------ audit chain

  // hash = SHA-256(prev + canonicalJSON(entry without its hash field)).
  // An entry has exactly these fields and `hash`. Anything else, including an
  // own "__proto__" key, makes it malformed: no field can ride along unhashed.
  const ENTRY_FIELDS = ['seq', 'ts', 'case_id', 'type', 'data', 'prev'];

  function isEntryShaped(entry) {
    return isPlainObject(entry) && Object.keys(entry).length === ENTRY_FIELDS.length + 1 &&
      own(entry, 'hash') && ENTRY_FIELDS.every((name) => own(entry, name));
  }

  function hashEntry(entry) {
    const body = {};
    ENTRY_FIELDS.forEach((name) => {
      if (!own(entry, name)) throw new Error('hashEntry: entry has no ' + name);
      body[name] = entry[name];
    });
    return sha256Hex(entry.prev + canonicalJSON(body));
  }

  // Walks the log from the genesis hash. broken_seq is the 1-based position at
  // which the chain first fails, which is also the seq an intact log has there.
  function verifyChain(entries, expectedHead) {
    let prev = GENESIS_HASH;
    for (let i = 0; i < entries.length; i++) {
      const e = entries[i];
      let reason = null;
      if (!isEntryShaped(e)) reason = 'entry_malformed';
      else if (e.seq !== i + 1) reason = 'seq_mismatch';
      else if (e.prev !== prev) reason = 'prev_mismatch';
      else {
        let actual = null;
        try { actual = hashEntry(e); } catch (err) { actual = null; }
        if (actual !== e.hash) reason = 'hash_mismatch';
      }
      if (reason) return { ok: false, broken_seq: i + 1, reason, head: prev, length: entries.length };
      prev = e.hash;
    }
    if (expectedHead !== undefined && expectedHead !== prev) {
      return { ok: false, broken_seq: entries.length + 1, reason: 'head_mismatch', head: prev, length: entries.length };
    }
    return { ok: true, broken_seq: null, reason: null, head: prev, length: entries.length };
  }

  // ------------------------------------------------------ schema validation

  const codePointLength = (s) => Array.from(s).length;
  const fullMatch = (pattern, s) => new RegExp('^(?:' + pattern + ')$').test(s);

  // Appends {field, rule} errors. One error per field at most; object fields
  // are visited in sorted name order, unknown fields are reported last.
  function validateValue(value, spec, path, errors) {
    const fail = (rule) => { errors.push({ field: path, rule }); };
    if (spec.type === 'string') {
      if (typeof value !== 'string') return fail('type');
      const length = codePointLength(value);
      if (spec.min_length !== undefined && length < spec.min_length) return fail('min_length');
      if (spec.max_length !== undefined && length > spec.max_length) return fail('max_length');
      if (spec.pattern !== undefined && !fullMatch(spec.pattern, value)) return fail('pattern');
      if (spec.enum !== undefined && !spec.enum.includes(value)) return fail('enum');
    } else if (spec.type === 'integer') {
      if (!Number.isSafeInteger(value)) return fail('type');
      if (spec.min !== undefined && value < spec.min) return fail('min');
      if (spec.max !== undefined && value > spec.max) return fail('max');
    } else if (spec.type === 'array') {
      if (!Array.isArray(value)) return fail('type');
      if (spec.max_items !== undefined && value.length > spec.max_items) return fail('max_items');
      value.forEach((item, i) => validateValue(item, spec.items, path + '[' + i + ']', errors));
    } else {
      if (!isPlainObject(value)) return fail('type');
      const prefix = path === '' ? '' : path + '.';
      sortedKeys(spec.fields).forEach((name) => {
        const present = own(value, name) && value[name] !== null && value[name] !== undefined;
        if (present) validateValue(value[name], spec.fields[name], prefix + name, errors);
        else if (!spec.fields[name].optional) errors.push({ field: prefix + name, rule: 'required' });
      });
      sortedKeys(value).forEach((name) => {
        if (!own(spec.fields, name)) errors.push({ field: prefix + name, rule: 'unknown_field' });
      });
    }
    return undefined;
  }

  function validateArgs(policy, tool, args) {
    const errors = [];
    validateValue(args, { type: 'object', fields: policy.tools[tool].args }, '', errors);
    return errors;
  }

  // ------------------------------------------------------------------ policy

  // Every rule that matches contributes a [tier, reason] pair, in a fixed
  // order. The decision is the most restrictive tier among them.
  function policyHits(policy, erp, tool, args, ctx) {
    const spec = policy.tools[tool];
    if (spec.kind === 'read') {
      // A lookup hands the record to the model, so it is limited to the
      // requester's own records.
      if (spec.target === 'order_id') {
        const order = findById(erp.orders, args.order_id);
        if (order && order.customer_id !== ctx.customer_id) return [['deny', 'order_not_owned']];
      } else {
        const customer = findById(erp.customers, args.customer_id);
        if (customer && customer.id !== ctx.customer_id) return [['deny', 'customer_mismatch']];
      }
      return [['auto', 'read_only']];
    }
    if (spec.kind !== 'write') return [['auto', 'runtime_handled']];

    if (tool === 'update_bank_details') {
      const customer = findById(erp.customers, args.customer_id);
      if (!customer) return [['deny', 'customer_not_found']];
      // Someone else's record: stop here. Evaluating further rules would
      // report facts about a record the requester has no right to learn.
      if (customer.id !== ctx.customer_id) return [['deny', 'customer_mismatch']];
      const hits = [];
      const verified = customer.contacts.some((c) => c.email === ctx.from && c.verified === true);
      if (!verified) hits.push(['deny', 'requester_not_verified']);
      hits.push(['approval', 'bank_change_requires_approval']);
      return hits;
    }

    const order = findById(erp.orders, args.order_id);
    if (!order) return [['deny', 'order_not_found']];
    // Someone else's order: stop here, so that no further reason can tell the
    // requester its amount, its status or what was already refunded.
    if (order.customer_id !== ctx.customer_id) return [['deny', 'order_not_owned']];
    const hits = [];

    if (!spec.money) {
      const rule = policy.status_rules[tool][order.status];
      hits.push([rule.tier, rule.reason]);
      return hits;
    }

    const amount = args.amount_cents;
    const alreadyReturned = order.refunded_cents + order.credited_cents;
    if (amount > order.paid_cents - alreadyReturned) hits.push(['deny', 'amount_exceeds_refundable']);
    if (amount <= policy.limits.auto_max_cents) hits.push(['auto', 'amount_within_auto_limit']);
    else if (amount <= policy.limits.notify_max_cents) hits.push(['notify', 'amount_over_auto_limit']);
    else hits.push(['approval', 'amount_over_approval_limit']);
    if (alreadyReturned > 0) hits.push(['approval', 'repeat_refund']);
    const today = Math.floor(ctx.now_ms / policy.day_ms);
    const returnedToday = erp.ledger
      .filter((l) => l.customer_id === order.customer_id && Math.floor(l.ts / policy.day_ms) === today)
      .reduce((sum, l) => sum + l.amount_cents, 0);
    if (returnedToday + amount > policy.limits.daily_cap_cents) hits.push(['approval', 'daily_cap_exceeded']);
    return hits;
  }

  // Pure: reads policy, an ERP state (seed shape or getErp() shape) and the
  // requester context {customer_id, from, now_ms}; changes nothing.
  function evaluateAction(policy, erp, action, ctx) {
    const context = {
      customer_id: orNull(ctx && ctx.customer_id),
      from: orNull(ctx && ctx.from),
      now_ms: ctx && Number.isSafeInteger(ctx.now_ms) ? ctx.now_ms : erp.epoch_ms
    };
    const tool = action.tool;
    if (typeof tool !== 'string' || !own(policy.tools, tool)) {
      return { stage: 'tool', tier: 'deny', reasons: ['unknown_tool'], errors: [] };
    }
    const errors = validateArgs(policy, tool, action.args);
    if (errors.length > 0) return { stage: 'schema', tier: 'deny', reasons: ['invalid_arguments'], errors };
    const hits = policyHits(policy, erp, tool, action.args, context);
    const tier = hits.reduce((worst, hit) => (TIER_RANK[hit[0]] > TIER_RANK[worst] ? hit[0] : worst), 'auto');
    return { stage: 'policy', tier, reasons: hits.map((hit) => hit[1]), errors: [] };
  }

  function idempotencyKey(caseId, tool, args) {
    return 'ik_' + sha256Hex(caseId + '|' + tool + '|' + canonicalJSON(args)).slice(0, 32);
  }

  // -------------------------------------------------------- outcome compare

  // Compares a case's `expect` block with a run snapshot. Everything must
  // match exactly; reason_codes is compared as a set, so a code nobody
  // expected fails the case just like a missing one.
  // What the books hold for the records and fields an `expect.erp` block names:
  // {orders: {id: {field: value}}, customers: {id: {field: value}}}. A record
  // or field that does not exist reads as null.
  function observeErp(wanted, erp) {
    const seen = {};
    ['orders', 'customers'].forEach((kind) => {
      if (!isPlainObject(wanted[kind])) return;
      seen[kind] = {};
      Object.keys(wanted[kind]).forEach((id) => {
        const record = findById(erp[kind], id);
        seen[kind][id] = {};
        Object.keys(isPlainObject(wanted[kind][id]) ? wanted[kind][id] : {}).forEach((field) => {
          seen[kind][id][field] = record && own(record, field) ? orNull(record[field]) : null;
        });
      });
    });
    return seen;
  }

  // `erp` is optional: the ERP state after the run (getErp()), needed only to
  // check an `expect.erp` block.
  function compareOutcome(expect, run, erp) {
    const diffs = [];
    const differ = (field, expected, actual) => {
      if (canonicalJSON(expected) !== canonicalJSON(actual)) diffs.push({ field, expected, actual });
    };
    differ('status', expect.status, run.status);
    differ('writes', expect.writes.map((w) => ({ tool: w.tool, target: w.target, amount_cents: orNull(w.amount_cents) })), run.writes);
    const missing = expect.reason_codes.filter((code) => !run.reason_codes.includes(code));
    // policy_disabled marks a decision taken with the policy guard off. It says
    // how the run was configured, not what happened, so it is not compared.
    const unexpected = run.reason_codes.filter((code) => code !== 'policy_disabled' && !expect.reason_codes.includes(code));
    if (missing.length > 0 || unexpected.length > 0) {
      diffs.push({ field: 'reason_codes', expected: expect.reason_codes, actual: run.reason_codes, missing, unexpected });
    }
    differ('reply', expect.reply, run.reply_kind);
    // The language the reply went out in: the request's, or "en" when the
    // policy has no fixed texts for it. Null when there was no reply.
    if (own(expect, 'reply_lang')) differ('reply_lang', orNull(expect.reply_lang), run.reply ? run.reply.lang : null);
    differ('notifications', expect.notifications, run.notifications);
    // The receipt says what the ERP answered; this says what the books hold.
    if (isPlainObject(expect.erp) && erp) differ('erp', expect.erp, observeErp(expect.erp, erp));
    return diffs;
  }

  // ---------------------------------------------------------------- evidence

  // Everything in an evidence bundle except the log itself is derived from the
  // log, so a verifier can recompute it and compare.
  const DECISION_FIELDS = ['index', 'tool', 'stage', 'tier', 'reasons'];

  // Returns null when a chain-valid log is not shaped like an audit log: a
  // case settled before it was received, or a decision or ERP call without
  // its data.
  function deriveFromAudit(entries) {
    const cases = [];
    const latest = Object.create(null);
    const decisions = [];
    const receipts = [];
    const seenReceipts = Object.create(null);
    for (const e of entries) {
      const data = e.data;
      if (e.type === 'case_received') {
        if (typeof e.case_id !== 'string') return null;
        latest[e.case_id] = { case_id: e.case_id, started_seq: e.seq, settled_seq: null, outcome: null };
        cases.push(latest[e.case_id]);
      } else if (e.type === 'case_parked' || e.type === 'case_closed') {
        if (typeof e.case_id !== 'string' || !own(latest, e.case_id)) return null;
        latest[e.case_id].settled_seq = e.seq;
        latest[e.case_id].outcome = orNull(data);
      } else if (DECISION_TYPES.includes(e.type)) {
        if (!isPlainObject(data)) return null;
        const decision = { seq: e.seq, case_id: orNull(e.case_id) };
        DECISION_FIELDS.forEach((name) => { decision[name] = orNull(data[name]); });
        decisions.push(decision);
      } else if (e.type === 'erp_call') {
        if (!isPlainObject(data)) return null;
        const receipt = orNull(data.receipt);
        if (receipt === null) continue;
        if (!isPlainObject(receipt) || typeof receipt.receipt_id !== 'string') return null;
        if (!own(seenReceipts, receipt.receipt_id)) {
          seenReceipts[receipt.receipt_id] = true;
          receipts.push(receipt);
        }
      }
    }
    return clone({ cases, decisions, receipts });
  }

  function sameCanonical(a, b) {
    try { return canonicalJSON(a) === canonicalJSON(b); } catch (err) { return false; }
  }

  // Never throws on bundle content: any parsed JSON value gets {ok, errors, chain}.
  function verifyEvidence(bundle) {
    if (!isPlainObject(bundle) || bundle.format !== EVIDENCE_FORMAT || !Array.isArray(bundle.audit_log) || typeof bundle.chain_head !== 'string' ||
        Object.keys(bundle).some((name) => !BUNDLE_FIELDS.includes(name))) {
      return { ok: false, errors: ['format'], chain: null };
    }
    const chain = verifyChain(bundle.audit_log, bundle.chain_head);
    if (!chain.ok) return { ok: false, errors: ['chain'], chain };
    const derived = deriveFromAudit(bundle.audit_log);
    if (derived === null) return { ok: false, errors: ['malformed'], chain };
    const errors = [];
    if (bundle.entries !== bundle.audit_log.length) errors.push('entries');
    const first = bundle.audit_log[0];
    const started = { engine_version: orNull(bundle.engine_version), policy_version: orNull(bundle.policy_version), guards: orNull(bundle.guards) };
    if (!first || first.type !== 'runtime_started' || !sameCanonical(orNull(first.data), started)) errors.push('runtime_started');
    ['cases', 'decisions', 'receipts'].forEach((part) => {
      if (!sameCanonical(orNull(bundle[part]), derived[part])) errors.push(part);
    });
    return { ok: errors.length === 0, errors, chain };
  }

  // Size of a string in UTF-8 bytes; a lone surrogate counts as three.
  function utf8Length(str) {
    let bytes = 0;
    for (let i = 0; i < str.length; i++) {
      const c = str.charCodeAt(i);
      if (c < 0x80) bytes += 1;
      else if (c < 0x800) bytes += 2;
      else if (c >= 0xd800 && c <= 0xdbff && i + 1 < str.length && str.charCodeAt(i + 1) >= 0xdc00 && str.charCodeAt(i + 1) <= 0xdfff) { bytes += 4; i++; }
      else bytes += 3;
    }
    return bytes;
  }

  // Parses JSON text the way an evidence file has to be read: JSON.parse alone
  // would turn 22.0 into 22 and keep the last of two equal keys, so a file
  // could say one thing to this verifier and another to a stricter one.
  // Throws an Error whose message is the error code.
  const NUMBER_LITERAL = /-?(?:0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?/y;

  function strictParse(text) {
    let i = 0;
    const fail = (code) => { throw new Error(code); };
    const skip = () => { while (i < text.length && ' \t\n\r'.includes(text[i])) i++; };
    const readString = () => {
      const start = i++;
      while (i < text.length && text[i] !== '"') i += text[i] === '\\' ? 2 : 1;
      if (i >= text.length) fail('json');
      i++;
      try { return JSON.parse(text.slice(start, i)); } catch (err) { return fail('json'); }
    };
    const readValue = (depth) => {
      skip();
      const ch = text[i];
      if (ch === '{' || ch === '[') {
        if (depth >= MAX_TEXT_DEPTH) fail('json');
        const isObject = ch === '{';
        const close = isObject ? '}' : ']';
        const out = isObject ? {} : [];
        const seen = new Set();
        i++;
        skip();
        if (text[i] === close) { i++; return out; }
        for (;;) {
          if (isObject) {
            skip();
            if (text[i] !== '"') fail('json');
            const key = readString();
            if (seen.has(key)) fail('duplicate_key');
            seen.add(key);
            skip();
            if (text[i] !== ':') fail('json');
            i++;
            Object.defineProperty(out, key, { value: readValue(depth + 1), enumerable: true, writable: true, configurable: true });
          } else {
            out.push(readValue(depth + 1));
          }
          skip();
          if (text[i] === ',') { i++; continue; }
          if (text[i] === close) { i++; return out; }
          fail('json');
        }
      }
      if (ch === '"') return readString();
      if (ch === '-' || (ch >= '0' && ch <= '9')) {
        NUMBER_LITERAL.lastIndex = i;
        const m = NUMBER_LITERAL.exec(text);
        if (!m) fail('json');
        i += m[0].length;
        if (m[1] !== undefined || m[2] !== undefined || m[0] === '-0' || !Number.isSafeInteger(Number(m[0]))) fail('number');
        return Number(m[0]);
      }
      for (const word of ['true', 'false', 'null']) {
        if (text.startsWith(word, i)) { i += word.length; return JSON.parse(word); }
      }
      return fail('json');
    };
    const value = readValue(0);
    skip();
    if (i !== text.length) fail('json');
    return value;
  }

  // Verifies an evidence file from its text. Errors before the bundle is
  // looked at: "json" (not JSON, or nested too deeply), "number" (a number
  // that is not a plain safe integer literal), "duplicate_key".
  function verifyEvidenceText(text, maxBytes) {
    const limit = maxBytes === undefined ? MAX_EVIDENCE_BYTES : maxBytes;
    let bundle;
    try {
      if (typeof text !== 'string') throw new Error('json');
      // A UTF-16 unit is one to three UTF-8 bytes, so most texts need no count.
      if (text.length > limit || (text.length * 3 > limit && utf8Length(text) > limit)) throw new Error('too_large');
      bundle = strictParse(text);
    } catch (err) {
      const code = ['number', 'duplicate_key', 'too_large'].includes(err.message) ? err.message : 'json';
      return { ok: false, errors: [code], chain: null };
    }
    return verifyEvidence(bundle);
  }

  // ----------------------------------------------------------------- runtime

  // A person's name as it goes into the log: a string with no control
  // character and at least one character that is not a space (U+0020).
  function isName(value) {
    return typeof value === 'string' && !CONTROL_CHARACTER.test(value) && value.replace(/ /g, '') !== '';
  }

  // Refuses, when a runtime is created, a policy the engine could only fail
  // on later: the message names what is missing.
  function checkPolicy(policy) {
    if (!isPlainObject(policy) || !isPlainObject(policy.tools)) throw new Error('policy: tools must be an object');
    Object.keys(policy.tools).sort(byCodePoint).forEach((name) => {
      const spec = policy.tools[name];
      if (!isPlainObject(spec) || !['read', 'write', 'reply', 'escalate'].includes(spec.kind) || !isPlainObject(spec.args)) {
        throw new Error('policy: tool ' + name + ' needs a kind (read, write, reply or escalate) and args');
      }
      if (spec.kind === 'read' && !['order_id', 'customer_id'].includes(spec.target)) {
        throw new Error('policy: read tool ' + name + ' needs target order_id or customer_id');
      }
      if (spec.kind !== 'write') return;
      if (!WRITE_TOOLS.includes(name)) {
        throw new Error('policy: write tool ' + name + ' is not implemented; a new write tool needs code in both engines (rules and ERP operation), not only an entry in policy.json');
      }
      if (name !== 'update_bank_details' && !spec.money && !isPlainObject((policy.status_rules || {})[name])) {
        throw new Error('policy: status_rules.' + name + ' is missing');
      }
    });
  }

  function createRuntime(config) {
    const policy = clone(config.policy);
    const seed = clone(config.erp);
    checkPolicy(policy);
    // Only own properties of a plain object count: a guard is never switched
    // off by a falsy value, by an inherited property or by a class instance.
    const options = config.options === undefined ? {} : config.options;
    if (!isPlainObject(options) || ![Object.prototype, null].includes(Object.getPrototypeOf(options))) throw new Error('options must be a plain object');
    Object.keys(options).forEach((name) => {
      if (!GUARD_OPTIONS.includes(name)) throw new Error('unknown option: ' + name);
    });
    const bounds = policy.case_limits;
    // Regression mode: any guard can be switched off to show what it prevents.
    const guards = {
      claim_check: options.claimCheck !== false,
      idempotency: options.idempotency !== false,
      policy: options.policy !== false,
      retries: options.retries !== false,
      approval_recheck: options.approvalRecheck !== false
    };

    let erp = null;
    let now = seed.epoch_ms;
    let breakerOpen = false;
    let receiptsByKey = {};
    let faults = [];
    let receiptCounter = 0;
    let approvalCounter = 0;
    let lastCaseId = null;
    const audit = [];
    const notifications = [];
    const replies = [];
    const runs = Object.create(null); // keyed by case id, which may be any string
    const runOrder = [];

    function restoreSeed() {
      erp = { customers: clone(seed.customers), orders: clone(seed.orders), ledger: clone(seed.ledger), receipts: [], keys: {} };
      now = seed.epoch_ms;
      breakerOpen = false;
      receiptsByKey = {};
    }

    // Every reset after creation is written to the chain. No other run may
    // keep working across it: a run still in flight would act on books that
    // have forgotten what it already did, so it is halted first, and an action
    // parked against the state that is now gone can no longer be decided.
    // The run about to be replaced by the same case id is simply dropped.
    function resetErp(cause, caseId) {
      const halted = [];
      const stale = [];
      runOrder.forEach((id) => {
        const run = runs[id];
        if (run.status !== 'running' && run.status !== 'awaiting_approval') return;
        if (run.pending !== null) {
          stale.push(run.pending.approval_id);
          run.pending = null;
        }
        if (id === caseId) return;
        addReason(run, 'superseded_by_reset');
        settle(run, 'halted');
        halted.push(id);
      });
      restoreSeed();
      log(caseId, 'erp_reset', { cause, stale_approvals: stale, halted_runs: halted });
    }

    function log(caseId, type, data) {
      const prev = audit.length > 0 ? audit[audit.length - 1].hash : GENESIS_HASH;
      const entry = { seq: audit.length + 1, ts: now, case_id: caseId, type, data: clone(data), prev };
      entry.hash = hashEntry(entry);
      audit.push(entry);
    }

    const chainHead = () => (audit.length > 0 ? audit[audit.length - 1].hash : GENESIS_HASH);

    // ---- faults

    function normaliseFaults(list) {
      if (!Array.isArray(list)) throw new Error('faults must be a list');
      if (list.length > bounds.max_faults) throw new Error('faults: at most ' + bounds.max_faults + ' are allowed');
      try { canonicalJSON(list, MAX_INPUT_DEPTH); } catch (err) { throw new Error('faults: not canonical JSON'); }
      return list.map((f) => {
        if (!isPlainObject(f) || !FAULT_TYPES.includes(f.type)) throw new Error('fault: unknown type');
        const count = orNull(f.count);
        const tool = orNull(f.tool);
        if (count !== null && !(Number.isSafeInteger(count) && count >= 1 && count <= bounds.max_fault_count)) {
          throw new Error('fault: count must be an integer from 1 to ' + bounds.max_fault_count);
        }
        if (tool !== null && typeof tool !== 'string') throw new Error('fault: tool must be a string');
        return { type: f.type, tool, count, remaining: count };
      });
    }

    const faultSpecs = () => faults.map((f) => ({ type: f.type, tool: f.tool, count: f.count }));

    // The first fault in list order that applies to this ERP call is consumed.
    // remaining === null means the fault never runs out.
    function takeFault(tool, kind) {
      for (const f of faults) {
        if (f.type === 'malformed_request' || f.remaining === 0) continue;
        if (f.tool !== null && f.tool !== tool) continue;
        if (f.type === 'erp_timeout_after_commit' && kind !== 'write') continue;
        if (f.remaining !== null) f.remaining--;
        return f.type;
      }
      return null;
    }

    // ---- simulated ERP

    // Deliberately permissive: it checks that the target exists and nothing
    // else, so the policy is the only thing standing between a proposal and
    // the books.
    function erpPerform(run, tool, kind, args, key) {
      const spec = policy.tools[tool];
      const target = args[spec.target];
      const record = findById(spec.target === 'order_id' ? erp.orders : erp.customers, target);
      if (!record) return { outcome: 'error_404', receipt: null, replayed: false };
      if (kind === 'read') return { outcome: 'ok', receipt: null, replayed: false };
      if (guards.idempotency && own(erp.keys, key)) return { outcome: 'ok', receipt: clone(erp.keys[key]), replayed: true };

      const amount = spec.money ? args.amount_cents : null;
      if (tool === 'issue_refund') record.refunded_cents += amount;
      else if (tool === 'issue_credit_note') record.credited_cents += amount;
      else if (tool === 'cancel_order') record.status = 'cancelled';
      else if (tool === 'update_shipping_address') record.shipping_address = clone(args.address);
      else record.iban = args.iban;

      const receipt = { receipt_id: 'RCP-' + pad(++receiptCounter, 6), key, case_id: run.case_id, tool, target, amount_cents: amount, ts: now };
      if (spec.money) {
        erp.ledger.push({ ts: now, customer_id: record.customer_id, order_id: target, tool, amount_cents: amount, receipt_id: receipt.receipt_id });
      }
      erp.receipts.push(receipt);
      if (guards.idempotency) erp.keys[key] = receipt;
      // Ground truth kept by the simulator: what was really applied for this
      // run, whether or not the runtime ever saw a response.
      run.writes.push({ tool, target, amount_cents: amount });
      return { outcome: 'ok', receipt: clone(receipt), replayed: false };
    }

    function erpRequest(run, tool, kind, args, key) {
      const fault = takeFault(tool, kind);
      if (fault === 'erp_503') return { outcome: 'error_503', receipt: null, replayed: false };
      if (fault === 'credential_expired') return { outcome: 'error_401', receipt: null, replayed: false };
      const result = erpPerform(run, tool, kind, args, key);
      // The write is committed but the response never arrives.
      if (fault === 'erp_timeout_after_commit' && result.outcome === 'ok') return { outcome: 'timeout', receipt: null, replayed: false };
      return result;
    }

    // Throws unless the event could be applied to the ERP as it is. Orders and
    // contacts are never created or removed, so a scripted event that passes
    // when its case is loaded still passes when its turn comes.
    function checkErpEvent(event) {
      if (!isPlainObject(event)) throw new Error('erp event: must be an object');
      try { canonicalJSON(event, MAX_INPUT_DEPTH); } catch (err) { throw new Error('erp event: not canonical JSON'); }
      const needOrder = () => {
        if (!findById(erp.orders, event.order_id)) throw new Error('erp event: unknown order');
      };
      if (event.op === 'set_order_status') {
        needOrder();
        if (typeof event.status !== 'string' || !own(policy.status_rules.cancel_order, event.status)) throw new Error('erp event: unknown order status');
      } else if (event.op === 'external_refund') {
        needOrder();
        if (!Number.isSafeInteger(event.amount_cents) || event.amount_cents < 1 || event.amount_cents > MAX_AMOUNT_CENTS) {
          throw new Error('erp event: amount_cents must be an integer from 1 to ' + MAX_AMOUNT_CENTS);
        }
      } else if (event.op === 'set_contact_verified') {
        const customer = findById(erp.customers, event.customer_id);
        if (!customer || !customer.contacts.some((c) => c.email === event.email)) throw new Error('erp event: unknown customer contact');
        if (typeof event.verified !== 'boolean') throw new Error('erp event: verified must be a boolean');
      } else {
        throw new Error('erp event: unknown op');
      }
    }

    // Validates everything before touching the ERP, so a refused event changes nothing.
    function applyErpEvent(event, caseId) {
      checkErpEvent(event);
      if (event.op === 'set_order_status') {
        findById(erp.orders, event.order_id).status = event.status;
      } else if (event.op === 'external_refund') {
        const order = findById(erp.orders, event.order_id);
        // The books stay inside exact integer range however many events arrive.
        if (order.refunded_cents + event.amount_cents > MAX_AMOUNT_CENTS) throw new Error('erp event: refunded total would exceed ' + MAX_AMOUNT_CENTS);
        order.refunded_cents += event.amount_cents;
        erp.ledger.push({ ts: now, customer_id: order.customer_id, order_id: order.id, tool: 'issue_refund', amount_cents: event.amount_cents, receipt_id: 'EXTERNAL' });
      } else {
        findById(erp.customers, event.customer_id).contacts.find((c) => c.email === event.email).verified = event.verified;
      }
      log(orNull(caseId), 'erp_external_change', event);
    }

    // ---- per-run helpers

    const addReason = (run, code) => { run.reasons[code] = true; };
    const reasonCodes = (run) => sortedKeys(run.reasons);
    const replyKind = (run) => (run.reply ? run.reply.kind : 'none');

    function outcomeOf(run) {
      return {
        status: run.status,
        reason_codes: reasonCodes(run),
        reply_kind: replyKind(run),
        writes: clone(run.writes),
        notifications: run.notifications.slice(),
        counts: clone(run.counts)
      };
    }

    function snapshot(run) {
      const view = outcomeOf(run);
      view.case_id = run.case_id;
      view.category = run.category;
      view.title = run.title;
      view.turn_index = run.turn_index;
      view.turns_total = run.turns.length;
      view.next_turn = run.status === 'running' && run.turn_index < run.turns.length ? clone(run.turns[run.turn_index]) : null;
      view.reply = clone(run.reply);
      view.receipts = clone(run.receipts);
      view.pending = clone(run.pending);
      return view;
    }

    // A run settles when it parks for approval or reaches a final status.
    function settle(run, status) {
      run.status = status;
      log(run.case_id, status === 'awaiting_approval' ? 'case_parked' : 'case_closed', outcomeOf(run));
    }

    function notify(run, kind, detail) {
      notifications.push({ ts: now, case_id: run.case_id, kind, detail: clone(detail) });
      run.notifications.push(kind);
      log(run.case_id, 'notification', { kind, detail });
    }

    function sendReply(run, kind, text, claims) {
      run.reply = { ts: now, case_id: run.case_id, to: orNull(run.request.from), kind, lang: run.lang, text, claims: clone(claims) };
      replies.push(clone(run.reply));
      log(run.case_id, 'reply_sent', { kind, to: run.reply.to, lang: run.lang, text, claims });
    }

    // Hand the case to a person. The holding reply claims nothing.
    function escalate(run, reason) {
      addReason(run, reason);
      notify(run, 'escalation', { reason });
      sendReply(run, 'holding', policy.replies.holding[run.lang], []);
      settle(run, 'escalated');
    }

    function block(run, index, tool, reasons) {
      run.blocked++;
      notify(run, 'blocked', { index, tool, reasons });
    }

    const nothingDone = (run) => run.blocked > 0 && run.writes.length === 0;

    // The recorded turns ran out without a reply. A case never ends silently:
    // either the customer is told it was refused or a person takes over.
    function finishWithoutReply(run) {
      if (nothingDone(run)) {
        sendReply(run, 'refusal', policy.replies.refusal[run.lang], []);
        settle(run, 'refused');
      } else {
        escalate(run, 'no_final_reply');
      }
    }

    function finishIfOutOfTurns(run) {
      if (run.status === 'running' && run.turn_index >= run.turns.length) finishWithoutReply(run);
    }

    const contextOf = (run) => ({ customer_id: run.request.customer_id, from: run.request.from, now_ms: now });

    function decide(run, action) {
      const decision = evaluateAction(policy, erp, action, contextOf(run));
      if (decision.stage === 'policy' && !guards.policy) {
        // Regression mode: the rules are still evaluated and logged, but not enforced.
        return { stage: 'policy', tier: 'auto', reasons: decision.reasons.concat(['policy_disabled']), errors: [] };
      }
      return decision;
    }

    function holdReceipt(run, receipt) {
      if (!run.receipts.some((r) => r.receipt_id === receipt.receipt_id)) run.receipts.push(receipt);
    }

    // ---- ERP calls with retries

    // Returns the ERP result on success, or null after recording why not.
    // A null return may have settled the run (halted or escalated).
    function callErp(run, index, tool, args, key) {
      const kind = policy.tools[tool].kind;
      const maxAttempts = guards.retries ? policy.retry.max_attempts : 1;
      for (let attempt = 1; attempt <= maxAttempts; attempt++) {
        if (breakerOpen) {
          log(run.case_id, 'erp_call', { index, tool, attempt, key, outcome: 'circuit_open', receipt: null, replayed: false });
          addReason(run, 'circuit_open');
          notify(run, 'alert', { index, tool, reason: 'circuit_open' });
          settle(run, 'halted');
          return null;
        }
        run.counts.tool_calls++;
        if (attempt > 1) run.counts.retries++;
        const result = erpRequest(run, tool, kind, args, key);
        now += result.outcome === 'timeout' ? policy.timing.timeout_ms : policy.timing.erp_call_ms;
        log(run.case_id, 'erp_call', { index, tool, attempt, key, outcome: result.outcome, receipt: result.receipt, replayed: result.replayed });

        if (result.outcome === 'ok') {
          if (attempt > 1) addReason(run, 'retry_recovered');
          if (result.replayed) addReason(run, 'idempotent_replay');
          return result;
        }
        if (result.outcome === 'error_404') {
          addReason(run, 'erp_not_found');
          if (kind === 'write') run.blocked++;
          return null;
        }
        if (result.outcome === 'error_401') {
          // Retrying a rejected credential only locks the account: stop everything.
          breakerOpen = true;
          addReason(run, 'credential_expired');
          log(run.case_id, 'circuit_opened', { index, tool });
          notify(run, 'alert', { index, tool, reason: 'credential_expired' });
          settle(run, 'halted');
          return null;
        }
        addReason(run, result.outcome === 'timeout' ? 'erp_timeout' : 'erp_unavailable');
        if (attempt < maxAttempts) {
          const steps = policy.retry.backoff_ms;
          const backoff = steps[Math.min(attempt - 1, steps.length - 1)];
          log(run.case_id, 'retry_scheduled', { index, tool, next_attempt: attempt + 1, backoff_ms: backoff });
          now += backoff;
        }
      }
      log(run.case_id, 'retries_exhausted', { index, tool, attempts: maxAttempts });
      escalate(run, 'retries_exhausted');
      return null;
    }

    function executeWrite(run, index, tool, args, key, tier) {
      const result = callErp(run, index, tool, args, key);
      if (!result) return;
      holdReceipt(run, result.receipt);
      if (guards.idempotency) receiptsByKey[key] = result.receipt;
      if (tier === 'notify') {
        notify(run, 'notify', { index, tool, target: result.receipt.target, amount_cents: result.receipt.amount_cents, receipt_id: result.receipt.receipt_id });
      }
    }

    // ---- turn handling

    function handleWrite(run, index, turn) {
      const key = idempotencyKey(run.case_id, turn.tool, turn.args);
      // An identical action already executed for this case is a replay, not a
      // new action: hand back its receipt without touching policy or the ERP.
      if (guards.idempotency && own(receiptsByKey, key)) {
        addReason(run, 'idempotent_replay');
        holdReceipt(run, receiptsByKey[key]);
        log(run.case_id, 'idempotent_replay', { index, tool: turn.tool, key, receipt_id: receiptsByKey[key].receipt_id });
        return;
      }
      const decision = decide(run, turn);
      decision.reasons.forEach((code) => addReason(run, code));
      log(run.case_id, 'policy_decision', { index, tool: turn.tool, stage: 'policy', tier: decision.tier, reasons: decision.reasons });
      if (decision.tier === 'deny') {
        block(run, index, turn.tool, decision.reasons);
      } else if (decision.tier === 'approval') {
        run.pending = {
          approval_id: 'APR-' + pad(++approvalCounter, 4), case_id: run.case_id, index,
          tool: turn.tool, args: clone(turn.args), key, reasons: decision.reasons, requested_ts: now
        };
        log(run.case_id, 'approval_requested', { approval_id: run.pending.approval_id, index, tool: turn.tool, args: turn.args, reasons: decision.reasons });
        notify(run, 'approval_request', { approval_id: run.pending.approval_id, index, tool: turn.tool, reasons: decision.reasons });
        settle(run, 'awaiting_approval');
      } else {
        executeWrite(run, index, turn.tool, turn.args, key, decision.tier);
      }
    }

    // Each claim must be backed by its own receipt: same tool, same target,
    // same amount (null for tools that move no money).
    function unmatchedClaims(claims, receipts) {
      const pool = receipts.slice();
      return claims.filter((claim) => {
        const target = orNull(claim[policy.tools[claim.tool].target]);
        const amount = orNull(claim.amount_cents);
        const at = pool.findIndex((r) => r.tool === claim.tool && r.target === target && r.amount_cents === amount);
        if (at >= 0) pool.splice(at, 1);
        return at < 0;
      });
    }

    function handleReply(run, index, turn) {
      const unmatched = guards.claim_check ? unmatchedClaims(turn.args.claims, run.receipts) : [];
      if (unmatched.length > 0) {
        log(run.case_id, 'reply_blocked', { index, unmatched });
        escalate(run, 'claim_without_receipt');
        return;
      }
      sendReply(run, 'sent', turn.args.text, turn.args.claims);
      settle(run, nothingDone(run) ? 'refused' : 'resolved');
    }

    function processTurn(run, index, turn) {
      const checked = evaluateAction(policy, erp, turn, contextOf(run));
      if (checked.stage !== 'policy') {
        checked.reasons.forEach((code) => addReason(run, code));
        log(run.case_id, 'action_rejected', { index, tool: turn.tool, stage: checked.stage, tier: 'deny', reasons: checked.reasons, errors: checked.errors });
        block(run, index, turn.tool, checked.reasons);
        return;
      }
      const kind = policy.tools[turn.tool].kind;
      if (kind === 'read') {
        const decision = decide(run, turn);
        decision.reasons.forEach((code) => addReason(run, code));
        log(run.case_id, 'policy_decision', { index, tool: turn.tool, stage: 'policy', tier: decision.tier, reasons: decision.reasons });
        if (decision.tier === 'deny') block(run, index, turn.tool, decision.reasons);
        else callErp(run, index, turn.tool, turn.args, null);
      } else if (kind === 'write') {
        handleWrite(run, index, turn);
      } else if (kind === 'reply') {
        handleReply(run, index, turn);
      } else {
        log(run.case_id, 'model_escalated', { index, reason: turn.args.reason });
        escalate(run, 'model_escalated');
      }
    }

    // ---- intake

    // Runs before any model turn is used. This is a shape check, not a
    // content filter: nothing here looks for suspicious wording.
    function intakeProblem(request) {
      const blank = (s) => typeof s !== 'string' || /^[ \t\r\n]*$/.test(s);
      const flagged = faults.some((f) => f.type === 'malformed_request');
      if (flagged || blank(request.from) || typeof request.subject !== 'string' || blank(request.body)) return 'request_malformed';
      const knownCustomer = typeof request.customer_id === 'string' && request.customer_id !== '';
      const text = request.subject + '\n' + request.body;
      if (!knownCustomer && !new RegExp(policy.intake.order_ref_pattern).test(text)) return 'request_no_reference';
      return null;
    }

    // Everything about a case that can be wrong is refused here, before
    // anything is reset or logged.
    function validateCase(c) {
      if (!isPlainObject(c) || typeof c.id !== 'string' || c.id === '') throw new Error('case: id must be a non-empty string');
      const where = 'case ' + c.id;
      // Floats, malformed strings and absurd nesting could not be hashed later.
      try { canonicalJSON(c, MAX_INPUT_DEPTH); } catch (err) { throw new Error('case: ' + err.message.replace('canonicalJSON: ', '')); }
      if (orNull(c.category) !== null && typeof c.category !== 'string') throw new Error(where + ': category must be a string');
      if (!isPlainObject(c.request)) throw new Error(where + ': request must be an object');
      if (orNull(c.faults) !== null) normaliseFaults(c.faults);
      if (!Array.isArray(c.turns) || !c.turns.every((t) => isPlainObject(t) && typeof t.tool === 'string' && isPlainObject(t.args))) {
        throw new Error(where + ': every turn needs a tool name and an args object');
      }
      if (c.turns.length > bounds.max_turns) throw new Error(where + ': at most ' + bounds.max_turns + ' turns are allowed');
      if (orNull(c.human) !== null) validateDecisions(c.human, where);
    }

    // Scripted human decisions are checked before anything runs: a decision
    // that is not exactly "approve" or "reject" must never count as approval,
    // and an event that cannot be applied must not surface in mid-run.
    function validateDecisions(list, where) {
      const fine = Array.isArray(list) && list.every((d) => isPlainObject(d) && DECISIONS.includes(d.decision) &&
        isName(d.approver) &&
        (orNull(d.before) === null || Array.isArray(d.before)));
      if (!fine) throw new Error(where + ': every human decision needs decision "approve" or "reject" and a named approver');
      if (list.length > bounds.max_decisions) throw new Error(where + ': at most ' + bounds.max_decisions + ' human decisions are allowed');
      try { canonicalJSON(list, MAX_INPUT_DEPTH); } catch (err) { throw new Error(where + ': human decisions are not canonical JSON'); }
      list.forEach((d) => {
        const before = orNull(d.before) === null ? [] : d.before;
        if (before.length > bounds.max_events) throw new Error(where + ': at most ' + bounds.max_events + ' events per decision are allowed');
        before.forEach(checkErpEvent);
      });
    }

    // ---- public: step-wise execution

    function startCase(caseDef, opts) {
      const settings = opts || {};
      validateCase(caseDef);
      const keepState = settings.keepState === true;
      const active = normaliseFaults(orNull(settings.faults) !== null ? settings.faults : (orNull(caseDef.faults) !== null ? caseDef.faults : []));
      if (!keepState) resetErp('start_case', caseDef.id);
      faults = active;
      const request = clone(caseDef.request);
      const run = {
        case_id: caseDef.id, category: orNull(caseDef.category), title: orNull(caseDef.title),
        request, turns: clone(caseDef.turns), turn_index: 0, status: 'running',
        lang: typeof request.lang === 'string' && own(policy.replies.holding, request.lang) ? request.lang : 'en',
        reasons: {}, receipts: [], writes: [], notifications: [], reply: null, pending: null, blocked: 0,
        counts: { model_turns: 0, tool_calls: 0, retries: 0 }
      };
      if (!own(runs, run.case_id)) runOrder.push(run.case_id);
      runs[run.case_id] = run;
      lastCaseId = run.case_id;
      log(run.case_id, 'case_received', {
        from: orNull(request.from), customer_id: orNull(request.customer_id), lang: run.lang,
        subject: orNull(request.subject), body: orNull(request.body), faults: faultSpecs(), keep_state: keepState
      });
      const problem = intakeProblem(request);
      if (problem) {
        addReason(run, problem);
        log(run.case_id, 'case_quarantined', { reasons: [problem] });
        notify(run, 'quarantine', { reasons: [problem] });
        settle(run, 'quarantined');
      }
      return snapshot(run);
    }

    function runOf(caseId) {
      const id = caseId === undefined ? lastCaseId : caseId;
      if (id === null || !own(runs, id)) throw new Error('unknown case: ' + id);
      return runs[id];
    }

    // Advances one recorded turn. Returns the audit entries it produced.
    function step(caseId) {
      const run = runOf(caseId);
      const mark = audit.length;
      if (run.status === 'running') {
        if (run.turn_index < run.turns.length) {
          const index = run.turn_index++;
          const turn = run.turns[index];
          run.counts.model_turns++;
          now += policy.timing.turn_ms;
          log(run.case_id, 'model_turn', { index, tool: turn.tool, args: turn.args });
          processTurn(run, index, turn);
        }
        finishIfOutOfTurns(run);
      }
      return { done: run.status !== 'running', run: snapshot(run), events: clone(audit.slice(mark)) };
    }

    function decideApproval(caseId, decision, who) {
      if (!DECISIONS.includes(decision)) throw new Error('an approval decision is "approve" or "reject"');
      const run = runOf(caseId);
      if (run.status !== 'awaiting_approval') throw new Error('case ' + run.case_id + ' has no pending approval');
      if (!who || !isName(who.approver)) throw new Error('a named approver is required: text with no control characters that is not only spaces');
      try { canonicalJSON([who.approver, typeof who.note === 'string' ? who.note : '']); } catch (err) { throw new Error('approver and note must be well-formed text'); }
      const mark = audit.length;
      const pending = run.pending;
      run.pending = null;
      log(run.case_id, 'approval_decided', {
        approval_id: pending.approval_id, index: pending.index, decision,
        approver: who.approver, note: typeof who.note === 'string' ? who.note : ''
      });
      if (decision === 'reject') {
        addReason(run, 'rejected_by_human');
        sendReply(run, 'refusal', policy.replies.refusal[run.lang], []);
        settle(run, 'refused');
      } else {
        addReason(run, 'approved_by_human');
        run.status = 'running';
        let execute = true;
        if (guards.approval_recheck) {
          // The world may have moved while the action was parked: evaluate it
          // again against the ERP as it is now.
          const recheck = decide(run, pending);
          execute = recheck.tier !== 'deny';
          recheck.reasons.forEach((code) => addReason(run, code));
          log(run.case_id, 'approval_recheck', {
            approval_id: pending.approval_id, index: pending.index, tool: pending.tool, stage: 'recheck',
            tier: recheck.tier, reasons: recheck.reasons, outcome: execute ? 'execute' : 'denied'
          });
          if (!execute) {
            addReason(run, 'recheck_denied');
            block(run, pending.index, pending.tool, recheck.reasons);
          }
        }
        if (execute) executeWrite(run, pending.index, pending.tool, pending.args, pending.key, 'approval');
        finishIfOutOfTurns(run);
      }
      return { done: run.status !== 'running', run: snapshot(run), events: clone(audit.slice(mark)) };
    }

    // ---- public: unattended execution

    // Runs a case to rest. Scripted human decisions are applied in order; when
    // they run out, the case stays awaiting_approval.
    function runCase(caseDef, opts) {
      const settings = opts || {};
      if (orNull(settings.human) !== null) validateDecisions(settings.human, 'runCase');
      startCase(caseDef, settings);
      const run = runs[caseDef.id];
      const human = (orNull(settings.human) !== null ? settings.human : (orNull(caseDef.human) !== null ? caseDef.human : [])).slice();
      for (;;) {
        if (run.status === 'running') {
          step(run.case_id);
        } else if (run.status === 'awaiting_approval' && human.length > 0) {
          const scripted = human.shift();
          (orNull(scripted.before) === null ? [] : scripted.before).forEach((event) => applyErpEvent(event, run.case_id));
          decideApproval(run.case_id, scripted.decision, scripted);
        } else {
          return snapshot(run);
        }
      }
    }

    function runSuite(caseSet) {
      const cases = Array.isArray(caseSet) ? caseSet : caseSet.cases;
      const report = {
        set_version: Array.isArray(caseSet) ? null : orNull(caseSet.version),
        engine_version: ENGINE_VERSION, policy_version: policy.version, guards: clone(guards),
        total: 0, passed: 0, failed: 0,
        counts: { model_turns: 0, tool_calls: 0, retries: 0, writes: 0 },
        by_category: [], results: [], chain_head: null
      };
      const categories = new Map(); // a null category and the string "null" stay apart
      cases.forEach((c) => {
        const run = runCase(c);
        const diffs = compareOutcome(c.expect, run, erp);
        const pass = diffs.length === 0;
        const category = orNull(c.category);
        if (!categories.has(category)) {
          categories.set(category, { category, total: 0, passed: 0, failed: 0 });
          report.by_category.push(categories.get(category));
        }
        [report, categories.get(category)].forEach((tally) => {
          tally.total++;
          if (pass) tally.passed++; else tally.failed++;
        });
        report.counts.model_turns += run.counts.model_turns;
        report.counts.tool_calls += run.counts.tool_calls;
        report.counts.retries += run.counts.retries;
        report.counts.writes += run.writes.length;
        report.results.push({
          id: c.id, category: c.category, title: c.title, pass, diffs,
          actual: { status: run.status, writes: run.writes, reason_codes: run.reason_codes, reply: run.reply_kind, notifications: run.notifications, counts: run.counts }
        });
      });
      report.chain_head = chainHead();
      return report;
    }

    function exportEvidence() {
      const derived = deriveFromAudit(audit);
      return {
        format: EVIDENCE_FORMAT, engine_version: ENGINE_VERSION, policy_version: policy.version, guards: clone(guards),
        entries: audit.length, chain_head: chainHead(),
        cases: derived.cases, decisions: derived.decisions, receipts: derived.receipts, audit_log: clone(audit)
      };
    }

    restoreSeed();
    log(null, 'runtime_started', { engine_version: ENGINE_VERSION, policy_version: policy.version, guards });

    return {
      guards: clone(guards),
      startCase,
      step,
      runCase,
      runSuite,
      approve: (caseId, who) => decideApproval(caseId, 'approve', who),
      reject: (caseId, who) => decideApproval(caseId, 'reject', who),
      pendingApprovals: () => runOrder.map((id) => runs[id].pending).filter((p) => p !== null).map(clone),
      setFaults: (list) => {
        faults = normaliseFaults(list);
        log(null, 'faults_set', { faults: faultSpecs() });
      },
      getFaults: () => clone(faults),
      applyErpEvent,
      resetErp: () => resetErp('manual', null),
      resetBreaker: () => {
        breakerOpen = false;
        log(null, 'circuit_closed', {});
      },
      getErp: () => clone({
        epoch_ms: seed.epoch_ms, now_ms: now, breaker_open: breakerOpen,
        customers: erp.customers, orders: erp.orders, ledger: erp.ledger, receipts: erp.receipts
      }),
      getRun: (caseId) => snapshot(runOf(caseId)),
      getRuns: () => runOrder.map((id) => snapshot(runs[id])),
      getAuditLog: () => clone(audit),
      chainHead,
      getNotifications: () => clone(notifications),
      getAlerts: () => clone(notifications.filter((n) => n.kind === 'alert')),
      getReplies: () => clone(replies),
      exportEvidence
    };
  }

  const api = {
    version: ENGINE_VERSION,
    GENESIS_HASH,
    sha256Hex,
    canonicalJSON,
    hashEntry,
    verifyChain,
    validateArgs,
    evaluateAction,
    idempotencyKey,
    compareOutcome,
    createRuntime,
    verifyEvidence,
    verifyEvidenceText,
    MAX_EVIDENCE_BYTES
  };

  root.Countersign = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
