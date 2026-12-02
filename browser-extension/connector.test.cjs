const assert = require('node:assert/strict');
const {test} = require('node:test');
const connector = require('./connector.js');
const vm = require('node:vm');

const service = 'https://assistant.example.com:8443';
const target = 'https://forum.example.com';
function request(options = {}) {
  return {id: 'pairing01', code: 'pairing01.abcdefghijklmnopqrstuvwxyz', mode: 'repair', task_id: 4,
    start_url: target + '/daily', assistant_origin: service, expires_at: Date.now() + 240000,
    expected_account: {id: '19'}, ...options};
}

test('request validation rejects expired, forged, foreign and unsafe destinations', () => {
  assert.ok(connector.normalizeRequest(request(), service));
  for (const value of [request({expires_at: Date.now() - 1}), request({expires_at: Date.now() + 600000}),
    request({assistant_origin: 'https://elsewhere.example'}), request({start_url: 'http://forum.example.com'}),
    request({start_url: service}), request({code: 'wrong'}), request({mode: 'anything'}), request({task_id: -1})]) {
    assert.equal(connector.normalizeRequest(value, service), null);
  }
});

test('host permission may include other ports but only the exact bound origin is inspected', async () => {
  const inspected = [];
  let query;
  const api = {
    permissions: {contains: async () => true},
    tabs: {query: async (filter) => { query = filter; return [
      {id: 1, url: service + '/sites'},
      {id: 2, url: 'https://assistant.example.com:9443/sites'},
      {id: 3, url: service + '/redirected'},
      {id: 4, url: 'https://other.example.com/'},
    ]; }},
    scripting: {executeScript: async ({target: {tabId}}) => {
      inspected.push(tabId);
      return [{result: {assistant: true, origin: tabId === 3 ? 'https://assistant.example.com:9443' : service,
        request: JSON.stringify(request())}}];
    }},
  };
  const pending = await connector.pendingRequests(service, target, api);
  assert.deepEqual(query, {url: ['https://assistant.example.com/*']});
  assert.deepEqual(inspected, [1, 3]);
  assert.equal(pending.length, 1);
  assert.equal(pending[0].source_tab_id, 1);
});

test('revoked permission prevents querying any tabs', async () => {
  const api = {permissions: {contains: async () => false}, tabs: {query: async () => { throw Error('must not query'); }}};
  assert.deepEqual(await connector.pendingRequests(service, target, api), []);
});

test('navigation to a different port is rejected before reading its DOM', async () => {
  const api = {scripting: {executeScript: async ({func, args}) => {
    const context = vm.createContext({location: {origin: 'https://assistant.example.com:9443'},
      document: {querySelector() { throw Error('must not read DOM from a different port'); }}});
    const run = vm.runInContext('(' + func.toString() + ')', context);
    return [{result: run(...args)}];
  }}};
  const result = await connector.readAssistant({id: 1}, api, service);
  assert.equal(result.assistant, false);
  assert.equal(result.request, '');
});

test('pending requests match the target origin and deduplicate the same request', async () => {
  const api = {permissions: {contains: async () => true},
    tabs: {query: async () => [{id: 1, url: service}, {id: 2, url: service}]},
    scripting: {executeScript: async () => [{result: {assistant: true, origin: service, request: JSON.stringify(request())}}]},
  };
  assert.equal((await connector.pendingRequests(service, target, api)).length, 1);
  assert.equal((await connector.pendingRequests(service, 'https://other.example.com', api)).length, 0);
});
