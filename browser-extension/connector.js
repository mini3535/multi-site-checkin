// Only the explicitly bound assistant origin is stored. Requests stay in memory.
var SigninConnector = (() => {
  function assistantOrigin(value) {
    const url = new URL(value);
    if (url.username || url.password || (url.protocol !== 'https:'
        && !(url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname)))) {
      throw new Error('助手必须使用 HTTPS，或本机 localhost / 127.0.0.1。');
    }
    return url.origin;
  }

  function permissionPattern(value) {
    const url = new URL(assistantOrigin(value));
    return url.protocol + '//' + url.hostname + '/*';
  }

  async function readAssistant(tab, api = chrome, expectedOrigin = null) {
    const results = await api.scripting.executeScript({
      target: {tabId: tab.id},
      args: [expectedOrigin],
      func: (expectedOrigin) => {
        if (expectedOrigin && location.origin !== expectedOrigin) return {origin: location.origin, assistant: false, request: ''};
        const marker = document.querySelector('meta[name="signin-assistant"]');
        if (marker?.content !== '1') return {origin: location.origin, assistant: false, request: ''};
        const text = document.getElementById('signin-connector-request')?.textContent || '';
        return {origin: location.origin, assistant: marker?.content === '1',
          request: text.length <= 8192 ? text : ''};
      },
    });
    return results[0]?.result;
  }

  function normalizeRequest(raw, service, now = Date.now()) {
    try {
      const value = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!value || value.assistant_origin !== assistantOrigin(service)
          || !/^[A-Za-z0-9_-]{8,32}\.[A-Za-z0-9_-]{20,64}$/.test(value.code)
          || value.id !== value.code.split('.')[0]
          || !['form', 'repair', 'discovery'].includes(value.mode)
          || !Number.isFinite(value.expires_at) || value.expires_at <= now
          || value.expires_at > now + 310000) return null;
      let target = null;
      if (value.mode !== 'discovery') {
        target = new URL(value.start_url);
        if (target.protocol !== 'https:' || target.username || target.password
            || target.origin === service) return null;
      }
      const id = value.expected_account?.id;
      const expected = typeof id === 'string' && /^[1-9][0-9]{0,15}$/.test(id)
        && Number.isSafeInteger(Number(id)) ? {id, label: '账号 ID ' + id} : null;
      if (value.mode === 'repair' && (!Number.isSafeInteger(value.task_id) || value.task_id <= 0)) return null;
      return {id: value.id, code: value.code, mode: value.mode, expires_at: value.expires_at,
        assistant_origin: service, target_origin: target?.origin || null,
        start_url: target?.href || '', task_id: value.task_id || null,
        task_name: typeof value.task_name === 'string' ? value.task_name.slice(0, 80) : '',
        expected_account: expected};
    } catch { return null; }
  }

  async function pendingRequests(service, targetOrigin, api = chrome) {
    if (assistantOrigin(service) !== service) return [];
    const pattern = permissionPattern(service);
    if (!await api.permissions.contains({origins: [pattern]})) return [];
    const tabs = await api.tabs.query({url: [pattern]});
    const requests = new Map();
    for (const tab of tabs) {
      try {
        // Chrome host patterns ignore ports. Check the exact origin twice.
        if (!tab.url || new URL(tab.url).origin !== service) continue;
        const page = await readAssistant(tab, api, service);
        if (!page?.assistant || page.origin !== service) continue;
        const request = normalizeRequest(page.request, service);
        if (request && (!request.target_origin || request.target_origin === targetOrigin)) {
          requests.set(request.id, {...request, source_tab_id: tab.id});
        }
      } catch { /* Closed, restricted or navigated tabs are not candidates. */ }
    }
    return [...requests.values()];
  }

  async function stillPending(request, api = chrome) {
    const page = await readAssistant({id: request.source_tab_id}, api, request.assistant_origin);
    if (!page?.assistant || page.origin !== request.assistant_origin) return false;
    const current = normalizeRequest(page.request, request.assistant_origin);
    return !!current && current.code === request.code && current.mode === request.mode
      && current.target_origin === request.target_origin && current.task_id === request.task_id
      && current.expected_account?.id === request.expected_account?.id;
  }

  return {assistantOrigin, permissionPattern, readAssistant, normalizeRequest, pendingRequests, stillPending};
})();
if (typeof module !== 'undefined') module.exports = SigninConnector;
