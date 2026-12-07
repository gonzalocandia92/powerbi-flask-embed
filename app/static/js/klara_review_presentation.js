/*
 * Presentation card of the review detail (AI renderer): which version the run presents, links to both versions,
 * and "Regenerar diseño".
 *
 * A module of its own so the review controller does not grow a second concern: it only receives an
 * `onRegenerated` callback (the detail's `refresh`). The server decides whether regenerating is allowed
 * (`regenerate.allowed` / `reason`); this file only shows it. `presentPresentation` is pure (Node-tested), and the
 * controller receives everything it touches.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.KlaraReviewPresentation = api;
})(typeof self !== 'undefined' ? self : this, function (root) {
  'use strict';

  const REF_IDS = Object.freeze({
    card: 'rv-presentation-card', kind: 'rv-presentation-kind', detail: 'rv-presentation-detail',
    links: 'rv-presentation-links', designSystem: 'rv-presentation-design-system',
    regenerate: 'rv-presentation-regenerate', hint: 'rv-presentation-hint', message: 'rv-presentation-message',
  });
  const REGENERATE_TIMEOUT_MS = 600000;   // the proxy's read timeout: the server bounds the design below it

  const REASONS = Object.freeze({
    ai_presentation_disabled: 'La presentación con IA está deshabilitada en este entorno.',
    run_not_completed: 'La ejecución todavía no terminó correctamente.',
    review_pinned: 'El PDF de la revisión ya está fijado: el diseño no puede cambiar.',
    preparation_in_progress: 'Se está generando el PDF o un diseño. Intentá en unos minutos.',
    admin_required: 'Solo un administrador puede regenerar el diseño.',
  });

  const FALLBACKS = Object.freeze({
    presentation_superseded: 'Otra operación tomó el informe mientras se diseñaba; no se cambió la versión presentada.',
    print_overflow: 'El diseño se salía de la página al imprimirlo.',
    print_too_many_pages: 'El diseño tenía demasiadas páginas.',
    print_too_few_pages: 'El diseño no tenía páginas.',
    print_engine_unavailable: 'El motor de impresión no está disponible.',
    print_check_timeout: 'La verificación de impresión tardó demasiado.',
    report_designer_not_configured: 'El rol report_designer no tiene un modelo asignado.',
    report_designer_billing_limit_exceeded: 'Se alcanzó el límite de consumo de IA para este Report.',
    report_designer_timeout: 'El modelo tardó demasiado en diseñar.',
    report_designer_invalid_output: 'El modelo devolvió un diseño inválido (también después de corregirlo).',
    report_designer_execution_failed: 'Falló la llamada al modelo de diseño.',
  });

  function designSystemLabel(ds) {
    return ds ? ds.id + (ds.version ? ' v' + ds.version : '') : null;
  }

  // payload: GET /report-runs/<id>/presentation
  function presentPresentation(payload) {
    const presented = payload.presented || null;
    const standard = payload.standard || null;
    const isAi = !!presented && presented.kind === 'ai';
    const links = [];
    if (presented) links.push({text: 'Ver versión presentada', href: presented.html_url, icon: 'eye'});
    if (isAi && standard) links.push({text: 'Ver versión estándar', href: standard.html_url, icon: 'file-earmark-text'});
    const regenerate = payload.regenerate || {allowed: false, reason: null};
    const requested = payload.requested || {};
    const options = payload.design_systems || [];
    const current = isAi && presented.design_system ? presented.design_system.id : (requested.design_system_id || null);
    return {
      visible: !!presented,
      kind: isAi ? {label: 'Diseño con IA', tone: 'info'} : {label: 'Estándar', tone: 'neutral'},
      detail: isAi
        ? 'Design system ' + designSystemLabel(presented.design_system) + ' · revisión ' + presented.revision
        : (requested.mode === 'ai' ? 'Se pidió un diseño con IA y se presenta la versión estándar.' : 'Versión determinista.'),
      links,
      // The selector is offered only when regenerating is possible and there is a real choice.
      designSystems: regenerate.allowed && options.length > 1
        ? options.map(item => ({value: item.id, label: item.name + ' (' + item.id + ')', selected: item.id === current}))
        : [],
      regenerate: {
        visible: regenerate.allowed || regenerate.reason !== 'admin_required',
        enabled: !!regenerate.allowed,
        label: isAi ? 'Regenerar diseño' : 'Diseñar con IA',
        hint: regenerate.allowed ? 'Crea una revisión nueva del HTML y pasa a ser la presentada.'
          : (REASONS[regenerate.reason] || ''),
      },
    };
  }

  // outcome: the `outcome` of POST regenerate-design (PresentationOutcome.to_payload()).
  function outcomeMessage(outcome) {
    if (outcome && outcome.presented === 'ai') return {text: 'Diseño regenerado: es la nueva versión presentada.', level: 'success'};
    const reason = outcome && outcome.fallback_reason;
    return {text: 'No se pudo regenerar el diseño' + (reason ? ': ' + (FALLBACKS[reason] || reason) : '') +
      '. Se mantiene la versión que ya se presentaba.', level: 'warning'};
  }

  function createPresentationController({api, dom, refs, doc, config, onRegenerated}) {
    const runId = config.runId;
    const state = {model: null, busy: false};

    function render() {
      const model = state.model;
      dom.show(refs.card, !!model && model.visible);
      if (!model || !model.visible) return;
      refs.kind.replaceChildren(dom.statusPill(doc, model.kind));
      refs.detail.textContent = model.detail;
      refs.links.replaceChildren(...model.links.map(item => dom.link(doc, {
        text: item.text, href: item.href, icon: item.icon, newTab: true, className: 'ai-btn-ghost btn-sm'})));
      refs.designSystem.replaceChildren(...model.designSystems.map(item => {
        const option = dom.el(doc, 'option', '', item.label);
        option.value = item.value;
        option.selected = item.selected;
        return option;
      }));
      dom.show(refs.designSystem, model.designSystems.length > 0);
      dom.show(refs.regenerate, model.regenerate.visible);
      refs.regenerate.textContent = state.busy ? 'Diseñando…' : model.regenerate.label;
      refs.regenerate.disabled = state.busy || !model.regenerate.enabled;
      refs.hint.textContent = state.busy ? 'Puede tardar unos minutos: el modelo diseña y se verifica la impresión.'
        : model.regenerate.hint;
    }

    async function load() {
      try {
        state.model = presentPresentation(await api.getPresentation(runId));
      } catch (_) {
        state.model = null;   // informative card: a failure here never hides the review
      }
      render();
    }

    async function regenerate() {
      if (state.busy || !state.model || !state.model.regenerate.enabled) return;
      state.busy = true;
      dom.showAlert(refs.message, '');
      render();
      const chosen = state.model.designSystems.length ? refs.designSystem.value : null;
      try {
        const result = await api.regenerateDesign(runId, chosen, {timeoutMs: REGENERATE_TIMEOUT_MS});
        state.model = presentPresentation(result.presentation);
        const message = outcomeMessage(result.outcome);
        dom.showAlert(refs.message, message.text, message.level);
        if (onRegenerated) await onRegenerated();
      } catch (error) {
        dom.showAlert(refs.message, (error && error.message) || 'No se pudo regenerar el diseño.', 'danger');
        await load();
      } finally {
        state.busy = false;
        render();
      }
    }

    function init() {
      refs.regenerate.addEventListener('click', regenerate);
      return load();
    }

    return {init, load, regenerate, state: () => state};
  }

  // Mounted next to the detail controller; skipped (card hidden) when the page has no presentation endpoints.
  function mount({config, csrf, doc, fetchImpl, modules, onRegenerated}) {
    const found = Object.assign({KlaraReviewApi: root.KlaraReviewApi, KlaraReviewDom: root.KlaraReviewDom}, modules);
    const endpoints = config.presentationEndpoints || {};
    if (!endpoints.presentation) return null;
    const refs = found.KlaraReviewDom.collectRefs(doc, REF_IDS);
    const controller = createPresentationController({
      api: found.KlaraReviewApi.createReviewApi({endpoints, csrf, fetchImpl}),
      dom: found.KlaraReviewDom, refs, doc, config, onRegenerated,
    });
    controller.init();
    return controller;
  }

  return {REF_IDS, presentPresentation, outcomeMessage, createPresentationController, mount};
});
